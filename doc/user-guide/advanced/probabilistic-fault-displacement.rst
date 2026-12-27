.. _probabilistic-fault-displacement:

Probabilistic Fault Displacement Calculator
============================================

Since version 3.27 the OpenQuake engine can compute probabilistic fault
displacement hazard (PFDHA), i.e. the hazard of permanent fault
displacement (in meters) at the surface, in addition to the classical
ground-shaking hazard. The calculation mode is ``displacement``.

While the classical calculators estimate the intensity of ground shaking
(PGA, spectral acceleration, ...) at a site, the displacement calculator
estimates the probability that the ground next to a fault is displaced
by more than a given amount in the investigation time. This is the
quantity of interest for the design of infrastructure that crosses active
faults (pipelines, roads, bridges) and for fault-rupture hazard maps.

How it works
-------------

The engine reads simple, complex, kite, characteristic, multi-fault and
non-parametric sources. For Poisson occurrences, the annual exceedance
rates at each site for a surface-reaching rupture are

- the *principal* rate, for displacement on the fault trace itself,
  ``lambda_p = rate * P(SR) * P(D > d | SR) * W_p(r)``;
- the *distributed* rate, for displacement off the principal trace
  (distributed faulting), ``lambda_d = rate * P(SR) * P(D > d | SR, r) * G(r)``.

``P(SR)`` is the probability of surface rupture, ``P(D > d | ...)`` the
conditional probability of exceeding the displacement level ``d``,
``W_p(r)`` a rupture-location weight that accounts for the uncertainty
on the actual surface trace, and ``G(r)`` the distributed-rupture
weight.

``P(SR | m)``, from the primary surface-rupture model of the logic-tree
branch, gives the probability that a rupture of magnitude ``m`` breaks
the surface; it may also depend on the style of faulting or on the
geometry of the fault. Simple, complex and kite fault sources
float their ruptures along strike and down dip, giving each position the
same share of the rate of the magnitude. The fraction of positions at
the surface depends on the mesh and is not applied on top of
``P(SR | m)``: for each magnitude and position along strike, the rate of
the positions down dip is shared by the positions there whose top edge
is within ``surface_rupture_depth_tolerance_km`` of the surface, which
provide the trace and its length, and ``P(SR | m)`` is applied once. On
a fault of varying width, the rate at a position along strike is
proportional to its number of positions down dip, and the hazard still
depends on the discretization. The hypocentral depth distribution of a
simple fault source (``hypoDepthDist``) is not used, with a warning: it
would select the positions down dip, i.e. act as a second probability of
surface rupture.

Where no position along strike reaches the surface, the rate there is
discarded as blind and the engine logs a warning. So a fault whose top
edge (for a simple fault, its upper seismogenic depth) is deeper than
the tolerance gives no displacement hazard, principal or distributed,
whatever ``P(SR | m)``; the depth taken from a PSHA model may need
changing. As in the classical calculator, a kite fault source generates
no rupture for a magnitude that does not fit its surface, and that rate
is lost. The ruptures of characteristic, multi-fault and non-parametric
sources are given one by one: one whose top edge is deeper than the
tolerance is skipped, without a warning (for a surface made of several
sections, the top edge is the area-weighted mean of theirs).

Occurrence probabilities
************************

For explicit probabilities of zero, one, two or more occurrences over
the investigation time, let ``q`` be the conditional probability of
exceeding a displacement level in one event, including the probability
of surface rupture and the location weights. Each rupture contributes
``P(no exceedance) = sum_k p(k) (1 - q)^k``. Independent ruptures
combine by multiplication of these probabilities. Mutually exclusive
source or rupture groups and clusters are rejected.

For example, ``probs_occur="0.2 0.8"`` in a non-parametric source
specifies at most one event. If ``q = 0.5``, the exceedance probability
is 0.4. Supply the probabilities for the job's ``investigation_time``.
The engine does not derive renewal probabilities from recurrence
parameters. For a multi-fault source use ``infer_occur_rates = false``
(the default) to retain the occurrence distribution. Setting it to true
infers a Poisson rate from the probability of zero occurrences.

For a negative binomial temporal occurrence model the probability of
no exceedance is ``(1 + alpha * rate * T * q)^(-1 / alpha)``. The
calculator uses the closed form to include the entire count distribution.

.. warning::

   For explicit counts, a model can round ``q`` to 1 at small displacement
   levels. At ``q = 1`` the exact rate is ``-log(p(0))``, infinite if
   ``p(0) = 0``. To keep statistics finite and the rate nondecreasing,
   the calculator uses the larger of ``-log(max(p(0), 1e-45))`` and the
   rate at the largest floating-point value below 1. This approximation
   can materially change weighted means and equivalent annual rates.
   Check individual realizations when interpreting these levels.

The faulting style (normal, reverse or strike-slip) of each
rupture is derived from its rake: normal for -150 <= rake <= -30,
reverse for 30 <= rake <= 150, strike-slip otherwise, and it selects
the branch sets with ``applyToStyle`` that apply to the rupture (the
ruptures of a multi-fault source can have different styles); another
value of ``applyToStyle`` is an error.

The PFD models are epistemic-regression models ported from the
`oq-pfdha <https://github.com/gem/oq-pfdha>`_ toolkit; the engine calls
them through the rate kernel in
:mod:`openquake.hazardlib.calc.displacement`. Unlike the ground-shaking
machinery there are no ground motion prediction equations (GMPEs): the
hazard levels are displacement thresholds in meters. For explicit
counts the calculator calls the kernel with a unit rate to obtain
the per-event exceedance probability.

Inputs
-------

job.ini
*******

A displacement job.ini is like a classical one, with the following
differences:

- ``calculation_mode = displacement``
- ``pfd_logic_tree_file`` is mandatory and replaces
  ``gsim_logic_tree_file`` (the two are mutually exclusive)
- the intensity measure type is ``Disp`` and the levels are
  displacements in meters
- if ``maximum_distance`` is not given, the default is 10 km

The PFD-specific parameters are:

- ``r_sigma_km``: two-sided mapping-error sigma (km) for the Petersen
  et al. (2011) Gaussian rupture-location weight. 0 (the default)
  selects the boxcar/complementary split instead.
- ``r_threshold_km``: half-width (km) of the on-trace
  principal-displacement zone for the boxcar rupture-location weight
  (used when ``r_sigma_km == 0``). Default: 0.1.
- ``near_far_threshold_km``: distance (km) below which a site is in
  the Visini et al. (2025) distributed-faulting 'near' regime.
  Default: 0.2.
- ``surface_rupture_depth_tolerance_km``: a rupture is at the surface
  if its top edge reaches within this depth (km). The floating sources
  use it to select the positions that carry the hazard (see above), not
  to reduce the rate; the buried ruptures of the other sources are
  skipped. Default: 0.01.

The standard statistics parameters work as in the classical
calculator: ``mean``, ``std``, ``max``, ``quantile_hazard_curves``,
and ``poes`` for the hazard maps.

The engine requires the site parameter ``vs30`` (a site model file or
the ``sites`` keyword argument, with the default value if not given).

PFD logic tree
**************

The PFD logic tree is an NRML ``<logicTree>`` file with up to five
branch sets, one per model slot:

- ``fdhaPrimarySRModel``: the principal surface-rupture probability
  model P(SR | M)
- ``fdhaPrimaryFDModel``: the principal displacement model
  P(D > d | SR, M, x/L)
- ``fdhaSecondarySRModel``: the distributed surface-rupture
  probability model P(D > 0 | M, r)
- ``fdhaSecondaryFDModel``: the distributed displacement model
  P(D > d | SR, M, r)
- ``fdhaCalcRSigma`` (optional): the value of ``r_sigma_km``, to be
  used as a calculation parameter inside the logic tree

The ``<uncertaintyModel>`` element is a model class name, optionally
followed by a TOML block of parameters, e.g.::

    <logicTreeBranch branchID="B2_PRIMARY_SURF_DISPL">
      <uncertaintyModel>
        [Youngs2003PrimaryFD]
        style = "normal"
        norm_disp_type = "AD"
      </uncertaintyModel>
      <uncertaintyWeight>1.0</uncertaintyWeight>
    </logicTreeBranch>

Branch sets can be conditional: the
``applyToBranches`` attribute limits a branch set to specific
upstream branches (see :ref:`applyTo attributes <logic-tree-apply-to>`).
The PFD logic tree is also *source-oriented*: a
branch set can carry the attributes ``applyToSources`` (a
space-separated list of source IDs) and ``applyToStyle`` (normal,
reverse or strike-slip), so that different model combinations can be
applied to different sources or faulting styles. As in the source model
logic tree, ``applyToSources`` names sources of the source models, and a
source that does not exist is an error. By the colon convention of the
engine, sources with IDs ``fault:17`` and ``fault:18`` are fragments of
the source ``fault``, which is the name to use; the copies of a source
repeated in several source models and the blocks of a split multi-fault
source belong to the source as well. The total number of
realizations of a displacement calculation is the product of the
number of source model realizations and the number of paths of the
PFD logic tree.

Example
--------

The engine repository contains a set of worked examples in
``openquake/qa_tests_data/pfd``. The minimal case (``case_1``) is
composed of a single-site job, a simple-fault source and a one-branch
PFD logic tree. The job.ini is::

    [general]
    description = pfd case_1
    calculation_mode = displacement

    [geometry]
    sites = 16.16573727 39.64704451

    [erf]
    rupture_mesh_spacing = 2.0
    width_of_mfd_bin = 0.1

    [calculation]
    investigation_time = 1.0
    intensity_measure_types_and_levels = {"Disp": [0.0001, 0.001, 0.01, 0.1, 1.0]}
    r_threshold_km = 0.1
    pfd_logic_tree_file = pfd_logic_tree.xml
    source_model_logic_tree_file = source_model_logic_tree.xml

    [output]
    mean = true

and the PFD logic tree selects one model per slot::

    <logicTree logicTreeID="lt_fdha_hazard_curve_minimal">
      <logicTreeBranchSet branchSetID="bs_1" uncertaintyType="fdhaPrimarySRModel">
        <logicTreeBranch branchID="B1">
          <uncertaintyModel>
            [Youngs2003PrimarySR]
            style = "all"
          </uncertaintyModel>
          <uncertaintyWeight>1.0</uncertaintyWeight>
        </logicTreeBranch>
      </logicTreeBranchSet>
      <logicTreeBranchSet branchSetID="bs_2" uncertaintyType="fdhaPrimaryFDModel"
                          applyToBranches="B1">
        <logicTreeBranch branchID="B2">
          <uncertaintyModel>
            [Youngs2003PrimaryFD]
            style = "normal"
            norm_disp_type = "AD"
          </uncertaintyModel>
          <uncertaintyWeight>1.0</uncertaintyWeight>
        </logicTreeBranch>
      </logicTreeBranchSet>
      <logicTreeBranchSet branchSetID="bs_3" uncertaintyType="fdhaSecondarySRModel"
                          applyToBranches="B2">
        <logicTreeBranch branchID="B3">
          <uncertaintyModel>
            [Youngs2003SecondarySR]
            version = 3
            style = "all"
          </uncertaintyModel>
          <uncertaintyWeight>1.0</uncertaintyWeight>
        </logicTreeBranch>
      </logicTreeBranchSet>
      <logicTreeBranchSet branchSetID="bs_4" uncertaintyType="fdhaSecondaryFDModel"
                          applyToBranches="B3">
        <logicTreeBranch branchID="B4">
          <uncertaintyModel>
            [Youngs2003SecondaryFD]
            style = "normal"
          </uncertaintyModel>
          <uncertaintyWeight>1.0</uncertaintyWeight>
        </logicTreeBranch>
      </logicTreeBranchSet>
    </logicTree>

Running the calculation::

    $ oq engine --run job.ini
    ...
      id | name
    4882 | Full Report
    4883 | Hazard Curves
    4884 | Hazard Curves per Source

Outputs
--------

The displacement calculator produces the same kind of outputs as the
classical calculator, with displacement levels in place of intensity
measure levels:

- hazard curves: the probability of exceedance of each displacement
  level in the investigation time for each site, stored as
  ``hcurves-stats`` (statistics over the realizations, e.g. the mean)
  and, when there is a single realization or
  ``individual_rlzs = true``, as ``hcurves-rlzs``.
  The export key is ``hcurves`` and produces files
  ``hazard_curve-<stat>-Disp_<id>.csv`` with one
  ``poe-<level>`` column per displacement level, e.g.::

      lon,lat,depth,poe-1.00000e-04,poe-1.00000e-03,poe-1.00000e-02,
      poe-1.00000e-01,poe-1.00000e+00
      16.16574,39.64704,0.00000,5.524193E-04,5.523678E-04,5.440485E-04,
      3.544071E-04,3.328750E-05

- hazard maps: set ``poes`` to get the displacement corresponding to
  each probability of exceedence; the export key is ``hmaps``
- per-source rates: each source's mean equivalent annual rate,
  as ``mean_rates_by_src`` (the export key is ``mean_rates_by_src``),
  useful to see which fault drives the hazard at a site; as in the
  classical calculator, the fragments of a source (``fault:17``,
  ``fault:18``) and its copies in several source models are added
  together under its name (``fault``)
- source information: ``source_info`` and ``source_data`` tables with
  the number of contexts, ruptures and the computation time per
  source

Hazard curves report probabilities of exceedance over the investigation
time T. The integrated rate is the negative logarithm of the probability
of no exceedance. The calculator takes statistics over these integrated
rates, then converts them to probabilities. The mean curve can therefore
differ from a weighted arithmetic mean of realization probabilities.
Use ``individual_rlzs = true`` for the individual probabilities.
``mean_rates_by_src`` reports mean integrated rates divided by T.
For non-Poisson models these are equivalent annual exceedance rates for
this window. Changing T requires the corresponding occurrence inputs.

Caveats
--------

- only sources that reach (almost) the surface contribute to the
  hazard: a source with no rupture having the top edge within
  ``surface_rupture_depth_tolerance_km`` is blind and is ignored, so
  the calculator is meant for active, shallow faulting sources
- the probability of surface rupture is the business of the primary
  surface-rupture model alone: do not correct the magnitude-frequency
  distribution of a floating source for the buried float positions,
  the engine already assigns their rate to the positions at the surface
- the displacement models are empirical regressions calibrated on
  specific datasets and faulting styles (see the tables below); a
  model should be applied only to sources with a compatible
  faulting style
- aggregate-definition primary displacement models (e.g.
  ``Lavrentiadis2023PrimaryFD_aggregate``) already include the
  distributed contribution in the principal term, so the distributed
  bucket is not added on top of them
- some models (e.g. ``Chiou2025PrimaryFD``) require the fault trace
  to be smoothed with an expensive reference-line algorithm (ECS);
  the engine builds the smoothed line only if at least one model in
  the logic tree declares it, and uses the raw fault segments
  otherwise
- the calculation reuses the classical machinery: the ground
  motion context maker is driven by a no-op GMPE that declares the
  distances and site parameters needed by the PFD models

Underlying PFD models
----------------------

The four model slots are populated with empirical models ported from
oq-pfdha. The class name is the one to be used in the
``<uncertaintyModel>`` element of the PFD logic tree. The
displacement definition follows the taxonomy of Sarmiento et al.
(2025): *principal* is the displacement on the principal fault
strand, *sum-of-principal* is the slip summed over the principal
strands within a measurement aperture, *aggregate* is the total
displacement including distributed faulting, and *distributed* is
the off-trace displacement. For class-level implementation details
and parameters, see the :ref:`PFD model API reference <openquake-pfd-api>`.

fdhaPrimarySRModel
******************

Models of the probability of principal surface rupture P(SR | M).

.. list-table::
   :header-rows: 1
   :widths: 28 40 20 28

   * - Model
     - Reference
     - Faulting style
     - Notes
   * - ``WC1993PrimarySR``
     - Wells & Coppersmith (1993), SRL 64(1), 54
     - all
     - magnitude-only logistic model
   * - ``Youngs2003PrimarySR``
     - Youngs et al. (2003), Earthq. Spectra 19(1)
     - ``style = "normal"`` or ``"all"``
     - normal-faulting subset or worldwide dataset
   * - ``MossRoss2011PrimarySR``
     - Moss & Ross (2011), BSSA 101(4)
     - reverse
     - 
   * - ``Moss2013PrimarySR``
     - Moss et al. (2013), SRL 84(3)
     - all
     - depends on the site vs30
   * - ``Takao2013PrimarySR``
     - Takao et al. (2013), JJAEE 9(2)
     - reverse, strike-slip
     - calibrated on Japanese earthquakes
   * - ``Pizza2023PrimarySR``
     - Pizza et al. (2023), BSSA 113(5)
     - all
     - coefficients per faulting style
   * - ``Yang2021PrimarySR``
     - Yang et al. (2021)
     - reverse
     - Australian stable continental region, 4 <= Mw <= 6.6
   * - ``Mammarella2024PrimarySR``
     - Mammarella et al. (2024)
     - all (from the rake)
     - Uses a magnitude-scaling relation, dip and seismogenic thickness
       ``Zs``. Simple fault sources, kite fault sources declared with a
       simple fault geometry and characteristic faults with a single
       simple geometry use the declared dip. Other ruptures use the mesh
       dip.

       For ``Zs``, PFD uses the declared lower depth of a simple fault,
       the deepest edge point of a floating complex fault or the deepest
       profile point of a kite fault (the declared lower depth if it is
       declared with a simple fault geometry, which the source writer
       also writes back). For characteristic or explicit
       complex surfaces it uses the deepest point on the declared
       bottom edge. For multi-fault ruptures the engine
       approximates ``Zs`` by the area-weighted mean of the section mesh
       bottoms. For an explicit rupture, its own bottom can underestimate
       ``Zs`` if the rupture ends above the base of the seismogenic layer.

       Setting ``dip_mu``, ``seismothickness`` or ``Zs_mu`` on a branch
       overrides the corresponding value for matching sources and
       triggers a warning. Use ``applyToSources`` to limit an independent
       estimate of ``Zs_mu`` to the sources it describes. Setting
       ``Zs_mu`` changes only the depth input.
   * - ``MammarellaEtAl2024PrimarySR``
     - Mammarella et al. (2024)
     - all
     - alias of ``Mammarella2024PrimarySR``
   * - ``FixedPrimarySR``
     - n/a
     - all
     - fixed probability, parameter ``value`` (default 1.0)

fdhaPrimaryFDModel
******************

Models of the probability of exceeding a principal displacement
threshold P(D > d | SR, M, x/L).

.. list-table::
   :header-rows: 1
   :widths: 30 40 20 28

   * - Model
     - Reference
     - Faulting style
     - Notes
   * - ``Youngs2003PrimaryFD``
     - Youngs et al. (2003), Earthq. Spectra 19(1)
     - normal
     - vertical component; parameter ``norm_disp_type`` = AD or MD
   * - ``MossRoss2011PrimaryFD``
     - Moss & Ross (2011), BSSA 101(4)
     - reverse
     - principal
   * - ``Takao2013PrimaryFD``
     - Takao et al. (2013), JJAEE 9(2)
     - reverse, strike-slip
     - principal; lognormal, parameter ``n_sigma``
   * - ``Petersen2011PrimaryFD``
     - Petersen et al. (2011), BSSA 101(2)
     - strike-slip
     - principal, lateral component
   * - ``Moss2022PrimaryFD``
     - Moss et al. (2022)
     - reverse
     - principal; AD or MD scaling
   * - ``Moss2024PrimaryFD``
     - Moss et al. (2024)
     - reverse
     - principal; parameter ``source`` (e.g. GIRS)
   * - ``Lavrentiadis2023PrimaryFD_principal``
     - Lavrentiadis & Abrahamson (2023), Earthq. Spectra 41(4)
     - normal, reverse, strike-slip
     - sum-of-principal
   * - ``Lavrentiadis2023PrimaryFD_aggregate``
     - Lavrentiadis & Abrahamson (2023), Earthq. Spectra 41(4)
     - normal, reverse, strike-slip
     - aggregate: includes the distributed contribution
   * - ``Kuehn2024PrimaryFD``
     - Kuehn et al. (2024)
     - normal, reverse, strike-slip
     - aggregate; optional epistemic sampling
   * - ``Chiou2025PrimaryFD``
     - Chiou et al. (2025)
     - strike-slip
     - sum-of-principal; requires the smoothed (ECS) reference line

fdhaSecondarySRModel
********************

Models of the probability of distributed surface rupture (i.e.
distributed displacement greater than zero) P(D > 0 | M, r).

.. list-table::
   :header-rows: 1
   :widths: 30 40 20 28

   * - Model
     - Reference
     - Faulting style
     - Notes
   * - ``Youngs2003SecondarySR``
     - Youngs et al. (2003), Earthq. Spectra 19(1)
     - all
     - parameter ``version``
   * - ``Petersen2011SecondarySR``
     - Petersen et al. (2011), BSSA 101(2)
     - strike-slip
     - parameter ``pixel_size`` (m)
   * - ``Petersen2011SecondarySR_default``
     - Petersen et al. (2011), BSSA 101(2)
     - strike-slip
     - default pixel size
   * - ``Takao2013SecondarySR``
     - Takao et al. (2013), JJAEE 9(2)
     - reverse, strike-slip
     - 
   * - ``Takao2014SecondarySR``
     - Takao et al. (2014)
     - reverse, strike-slip
     - 
   * - ``FerrarioLivio2021SecondarySR``
     - Ferrario & Livio (2021)
     - normal
     - 
   * - ``Rodriguez2023SecondarySR``
     - Rodriguez Padilla & Oskin (2023)
     - strike-slip
     - 
   * - ``Moss2022SecondarySR``
     - Moss et al. (2022)
     - reverse
     - parameter ``method``
   * - ``Visini2025SecondarySR``
     - Visini et al. (2025)
     - normal, reverse
     - combined A/B/C pipeline with ``Visini2025SecondaryFD``
   * - ``FixedSecondarySR``
     - n/a
     - all
     - fixed probability, parameter ``value`` (default 1.0)

fdhaSecondaryFDModel
********************

Models of the probability of exceeding a distributed displacement
threshold P(D > d | M, r).

.. list-table::
   :header-rows: 1
   :widths: 30 40 20 28

   * - Model
     - Reference
     - Faulting style
     - Notes
   * - ``Youngs2003SecondaryFD``
     - Youngs et al. (2003), Earthq. Spectra 19(1)
     - normal
     - vertical component
   * - ``Petersen2011SecondaryFD``
     - Petersen et al. (2011), BSSA 101(2)
     - strike-slip
     - lateral component
   * - ``Takao2013SecondaryFD``
     - Takao et al. (2013), JJAEE 9(2)
     - reverse, strike-slip
     - 
   * - ``Takao2016SecondaryFD``
     - Takao et al. (2016), JJAEE 16(2)
     - reverse, strike-slip
     - parameter ``case`` (1 or 2, Table 1)
   * - ``Moss2022SecondaryFD``
     - Moss et al. (2022)
     - reverse
     - parameter ``method``
   * - ``Visini2025SecondaryFD``
     - Visini et al. (2025)
     - normal, reverse
     - combined A/B/C pipeline with ``Visini2025SecondarySR``

fdhaCalcRSigma
**************

The optional fifth branch set does not select a model: each branch
gives a value of the calculation parameter ``r_sigma_km``, so that
different realizations can be run with a different mapping-error
uncertainty. The branch value is the sigma in kilometers, e.g.::

    <logicTreeBranchSet branchSetID="bs_5" uncertaintyType="fdhaCalcRSigma">
      <logicTreeBranch branchID="B5A">
        <uncertaintyModel>0.5</uncertaintyModel>
        <uncertaintyWeight>0.5</uncertaintyWeight>
      </logicTreeBranch>
      <logicTreeBranch branchID="B5B">
        <uncertaintyModel>1.0</uncertaintyModel>
        <uncertaintyWeight>0.5</uncertaintyWeight>
      </logicTreeBranch>
    </logicTreeBranchSet>

The ``fdhaCalcRSigma`` branch set is mutually exclusive with the scalar
``r_sigma_km`` parameter in the job.ini file: if both are given the
engine raises an error.
