# Implementing a new GSIM in the OpenQuake hazard library [provisional]

Below we provide a concise description of the process to be adopted for the creation of a new GSIM (i.e. GMPE or IPE) in the OpenQuake hazard library.

- Read the [Development guidelines](https://github.com/gem/oq-engine/blob/master/doc/contributing/development-guidelines.md)

- Fork the oq-engine master
https://help.github.com/articles/fork-a-repo

- Implement the new GSIM using as an example of a GSIM already in the oq-engine, whose functional form is similar to the new GSIM.
https://github.com/gem/oq-engine/tree/master/openquake/hazardlib/gsim

- Acceleration should be returned in units of g, and standard deviation values in natural logarithm. If this is not consistent with the original GMPE, then a conversion needs to be made.

- Use Python literals for constructor options. The engine converts
  ``pathlib`` paths to strings, NumPy arrays to lists, and NumPy scalars
  to Python scalars before checking the options and calling the
  constructor.

- Create verification tables following the examples that you find here:
https://github.com/gem/oq-engine/tree/master/openquake/hazardlib/tests/gsim/data
Usually we create verification tables using an independent code provided by the original authors of the new GSIM. If this is not possible - if available - we use an independent implementation available within code accessible on the web. If verification tables are missing, this must be clearly stated as in this example https://github.com/gem/oq-engine/blob/master/openquake/hazardlib/gsim/raghukanth_iyengar_2007.py#L119

- Create tests for the new GSIM using the examples available here 
https://github.com/gem/oq-engine/tree/master/openquake/hazardlib/tests/gsim

- When tests are passing, update the forked repository, rerun tests and if everything is still okay, open a pull request. To run the full suite of tests, open a terminal and run the following commands:

```bash
cd oq-engine;
pytest -xv openquake/hazardlib
```

- Update the following .rst file (needed to generate automatically documentation):
https://github.com/gem/oq-engine/blob/master/doc/api-reference/openquake.hazardlib.gsim.rst

- Check that the new code fulfils PEP 8 standards (usually we do this using tools such as flake8 https://pypi.python.org/pypi/flake8) 
https://www.python.org/dev/peps/pep-0008/

- A particular point to note is that, as explained in [Python documentation](https://docs.python.org/3.7/tutorial/datastructures.html#sets),
"Curly braces or the set() function can be used to create sets. Note: to create an empty set you have to use set(), not {}; the latter creates an empty dictionary".
Therefore assignment statements such as REQUIRES_RUPTURE_PARAMETERS = {'mag'} and REQUIRES_RUPTURE_PARAMETERS = set() are both correct.

- Update the changelog file 
https://github.com/gem/oq-engine/blob/master/debian/changelog following the [Developers notes](updating-the-changelog.md)

# Implementing a new conditional GSIM in the OpenQuake hazard library

Conditional GMPEs within OpenQuake are specified within `ModifiableGMPE`. We use `ModifiableGMPE` because it allows us to easily specify each conditional GMPE
that we wish to use to compute scalar intensity measure types (IMTs) not supported by the underlying GSIM, which we are conditioning the predictions of the
conditional GMPE upon. See `oq-engine/openquake/hazardlib/gsim/mgmpe/modifiable_gmpe.py` for more information on `ModifiableGMPE`.

For an example of this syntax within a GMPE XML, you can inspect `oq-engine/openquake/qa_test_data/classical/case_90/conditional_gmpes.xml`, within which
a different conditional GMPE is specified for each IMT not supported by the underlying GSIM (here the underlying GSIM is `AbrahamsonGulerce2020SInter`).

To implement a conditional GMPE within the OQ Engine, the implementation procedure differs slightly from a more conventional GMPE. 

The first thing to note, is that you must add an attribute to the parent `GSIM` class called `REQUIRES_IMTS` which is a list containing (as `imt` objects) the
IMTs required by the conditional GMPE for the conditioning process. For example, the `MacedoEtAl2019SInter` GMPE requires both `PGA` and `SA(1.0)` for the
prediction of `IA` (Arias Intensity) and therefore this information must be provided in the `GSIM` class for use within `ModifiableGMPE` when it is handling
the IMTs that are needed for each conditional GMPE. It is also important to emphasise that `REQUIRED_IMTS` is different to the information stored within
`DEFINED_FOR_INTENSITY_MEASURE_TYPES`.

The second thing to note, is that you must add `conditional = True` to
the `GSIM` class. If the `conditional` flag is missing or not set to
`True`, the engine will inform the user that the
proposed GMPE cannot be used for the prediction of conditioned
ground-motions for the `IMT` it has been specified for obtaining
predictions with. `ModifiableGMPE` will set the boolean attribute `from_mgmpe` when instantiating the conditional GMPE from within it - this permits raising a clear error message if the conditional GMPE was not
instantiated via `ModifiableGMPE`.

The third thing to note, is that the `compute` method of conditional GMPEs is less conventional (but still abides to the requirements defined within the `MetaGSIM`
metadata class). We recommend inspecting either the `MacedoEtAl2019SInter` or `AbrahamsonBhasin2020` GSIMs to understand how the `compute` method (and the variables
fed into it) are handled throughout the GSIM itself when computing the conditioned intensity measures. The main thing to take away is that the predictions from the
IMTs required by the conditional GMPE are stored in the dictionary called `base_preds` which is an argument into the `compute` method for conditional GMPEs.

Lastly, you can use regular `GSIM` unit tests, but you must make use of `modified_gsim` (which is found within `oq-engine/openquake/hazardlib/valid`) to instantiate a `GSIM` object
rather than a `GSIM_CLASS` (the latter is used in regular GSIM unit tests). Examples of this can be found in the unit tests for `MacedoEtAl2019SInter` and `AbrahamsonBhasin2020`.

# Implementing advanced GSIMs

Often GSIMs depend on a complicated set of parameters which are stored in a file, like for instance
tables in .hdf5 files. In this case one must take special care, in particular, *reading the file must be done in the ``__init__``
method and not in the ``compute`` method*, otherwise disasters may happen, as explained in the chapter "Ground Motion Models".

In recent versions of the engine, we introduced GSIMs
dependent on machine learning models, i.e. dependent on ``.onnx`` files. In that case the machine
learning model must be instantiated in the ``__init__`` method by using a
``PicklableInferenceSession`` class. Interested users should study the module
``taherian_2024_inland.py`` which is a simple example of how to implement such GSIMs.
Basically the ``__init__` method will have the form (the second argument
is the name of the GSIM, used in the error message if onnxruntime is not
installed)
```python
def __init__(self):
    self.session = PicklableInferenceSession(
        path_to_onnx_file, type(self).__name__)
```
and then ``self.session.run`` will be called in the ``compute`` method or in same helper
function called by the ``compute`` method. The ``PicklableInferenceSession`` takes case
of essential details like disabling the parallelization implemented by the machine
learning library which would interfer with the engine parallelization and would cause
disasters: for instance, we managed to totally freeze a machine with 128 cores due to excessive
parallelization involving 128x128=16384 threads, the only solution being a hard reboot.

A very common mistake when implementing advanced GSIMs that depends on other GSIMs, like for instance
the ``ModifiableGSIM`` class, is to instantiate the underlying GSIMs in the ``compute`` method.
This will apparently work well for most GSIMs, but as soon as one of the underlying GSIMs performs an expensive
operation at instantiation time, like reading an .onnx file of several megabytes, the performance of the
engine will be destroyed, since the ``compute`` method is called millions of times (at worse it will
correspond to the number of ruptures in the model).

## Sharing the computation across logic tree branches

Logic trees often contain several branches of the same GSIM differing only in
an option shifting the median, like ``sigma_mu_epsilon``. Such branches can
share the expensive part of the computation, which is then performed only once.
If your model uses the NSHM epistemic shift, set
``self.sigma_mu_epsilon`` from the constructor, then declare two methods on
the class:

- ``compute_adj(self, ctx, imts)`` computes the central part, which is
  shared by the branches with the same options. It returns a pair
  ``(mean_stds, adj)``: ``mean_stds`` is an array of shape ``(4, M, N)``
  holding ``(mean, sig, tau, phi)``, and ``adj`` is a dictionary mapping
  names to arrays, which is empty when there is nothing to share.
- ``apply_adj(self, ctx, imts, mean_stds, adj, sigma_mu_epsilon)`` applies
  the adjustment of a single branch. Its final argument names the branch
  option that changes the result:

```python
from openquake.hazardlib.gsim.abrahamson_2014 import get_epistemic_sigma

class MyGMPE(GMPE):
    def compute_adj(self, ctx: np.recarray, imts):
        mean_stds = np.zeros((4, len(imts), len(ctx)))
        mean, sig, tau, phi = mean_stds
        ...  # fill the central mean and standard deviations
        return mean_stds, {}  # the central adjustments, term -> array

    def apply_adj(self, ctx: np.recarray, imts, mean_stds, adj,
                   sigma_mu_epsilon):
        if sigma_mu_epsilon:
            mean_stds[0][:] += sigma_mu_epsilon * get_epistemic_sigma(ctx)
```

The arguments of ``apply_adj`` are the input context ``ctx``, the
``imts``, ``mean_stds``, which holds the output arrays as
``(mean, sig, tau, phi)``, so ``mean_stds[0]`` is the mean, and the
dictionary ``adj`` returned by ``compute_adj``. The method modifies the
output arrays in place. Parameters after these five standard arguments must
name constructor options used by the adjustment. The engine omits
those options from the central computation key, so branches with different
values can share the central computation.

You do not write ``compute`` in this case: ``MetaGSIM`` generates it from the
two methods, so direct calls run ``compute_adj`` followed by ``apply_adj``.
Inside ``ContextMaker``, ``compute_adj`` runs once for the branches with
matching central options, then each branch's ``apply_adj`` runs.

Both methods must be declared together, either on the class or inherited
from a parent class; declaring only one of them is an error, and so is
declaring ``compute`` in the same class as ``compute_adj`` or
``apply_adj``. A class that declares a plain ``compute`` opts out of the
sharing, and then the branches are computed one by one. A subclass can
override ``compute_adj`` or ``apply_adj`` and call the parent's method with
``super()``: the generated ``compute`` of the parent still applies only the
adjustment of the parent.
