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
by more than a given amount in the next year. This is the quantity of
interest for the design of infrastructure that crosses active faults
(pipelines, roads, bridges) and for fault-rupture hazard maps.

How it works
-------------

The engine reads a standard fault source model (simple, complex or
multi-fault sources). For each rupture and for each hazard site it
computes annual exceedance rates of displacement:

- the *principal* rate, for displacement on the fault trace itself,
  ``lambda_p = rate * P(SR) * P(D > d | SR) * W_p(r)``;
- the *distributed* rate, for displacement off the principal trace
  (distributed faulting), ``lambda_d = rate * P(SR) * P(D > d | SR, r) * G(r)``.

``P(SR)`` is the probability of surface rupture, ``P(D > d | ...)`` the
conditional probability of exceeding the displacement level ``d``,
``W_p(r)`` a rupture-location weight that accounts for the uncertainty
on the actual surface trace, and ``G(r)`` the distributed-rupture
weight.

``P(SR)`` is the only probability that a rupture of magnitude ``m``
breaks the surface, and it comes from the primary surface-rupture model
of the logic-tree branch. Simple, complex and kite fault sources float
their ruptures along strike and down dip, giving each position the same
share of the rate of the magnitude; the fraction of positions that
touch the surface depends on the mesh spacing and is not a probability.
So the engine sums the rate of each magnitude over the down-dip
positions and assigns it to the positions whose top edge is within
``surface_rupture_depth_tolerance_km`` of the surface, which provide the
geometry (trace, length, position along strike): for these sources
``lambda(m) * P(SR | m)`` is the rate of surface rupture, for any mesh.
The sum is done for each position along strike, so the distribution of
the rate along strike is kept also on complex and kite faults whose
width changes along strike; where no position at the surface exists
along strike, the rate there is discarded as blind (see below).
The ruptures of characteristic, multi-fault and non-parametric sources
are given one by one: one with a buried top edge is a blind rupture and
is skipped. A rupture given with the probabilities :math:`p(k)` of
:math:`k` occurrences in the investigation time (multi-fault sources with
``infer_occur_rates = false``, non-parametric sources) contributes, as in
the classical calculator, :math:`-\ln \sum_k p(k)\,(1 - q)^k` to the rate
over the investigation time, where :math:`q` is the probability that one
occurrence exceeds the displacement (the :math:`p(k)` are normalized to
sum to 1; for a negative binomial TOM the series is summed exactly).
Where :math:`q` is 1 (a certain exceedance, or a model that rounds
:math:`1 - q` to 0 at very small displacements), only :math:`p(0)` is
left and the rate is :math:`-\ln \max(p(0), 10^{-45})`, so that it stays
finite (103.6 where the occurrence is certain). Where the rate at the
largest :math:`q` below 1 is larger (three or more certain occurrences),
that rate is used instead, so that the curve never decreases toward
smaller displacements. Both are approximations, since a rounded :math:`q`
has lost :math:`1 - q`.
With ``infer_occur_rates = true`` the rate of a multi-fault rupture is
:math:`-\ln p(0) / T`: the probabilities of a source model refer to its
investigation time, which must be the one of the job. A floating source
with no position at the surface for a
magnitude (i.e. an upper seismogenic depth below the tolerance) is blind
as well: the engine logs a warning with the discarded rate.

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
hazard levels are displacement thresholds in meters, and the output
rates are annual.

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
        [YoungsEtAl2003PrimaryFD]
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
the source ``fault``, which is the name to use; the blocks of a split
multi-fault source belong to the source as well.
The total number of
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
            [YoungsEtAl2003PrimarySR]
            style = "all"
          </uncertaintyModel>
          <uncertaintyWeight>1.0</uncertaintyWeight>
        </logicTreeBranch>
      </logicTreeBranchSet>
      <logicTreeBranchSet branchSetID="bs_2" uncertaintyType="fdhaPrimaryFDModel"
                          applyToBranches="B1">
        <logicTreeBranch branchID="B2">
          <uncertaintyModel>
            [YoungsEtAl2003PrimaryFD]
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
            [YoungsEtAl2003SecondarySR]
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
            [YoungsEtAl2003SecondaryFD]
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

- hazard curves: the annual exceedance rate of each displacement
  level for each site, stored as ``hcurves-stats`` (statistics over
  the realizations, e.g. the mean) and, when there is a single
  realization or ``individual_rlzs = true``, as ``hcurves-rlzs``.
  The export key is ``hcurves`` and produces files
  ``hazard_curve-<stat>-Disp_<id>.csv`` with one
  ``poe-<level>`` column per displacement level, e.g.::

      lon,lat,depth,poe-1.00000e-04,poe-1.00000e-03,poe-1.00000e-02,
      poe-1.00000e-01,poe-1.00000e+00
      16.16574,39.64704,0.00000,5.524193E-04,5.523678E-04,5.440485E-04,
      3.544071E-04,3.328750E-05

- hazard maps: set ``poes`` to get the displacement corresponding to
  each probability of exceedence; the export key is ``hmaps``
- per-source rates: the mean annual rate contributed by each source,
  as ``mean_rates_by_src`` (the export key is ``mean_rates_by_src``),
  useful to see which fault drives the hazard at a site; as in the
  classical calculator, the fragments of a source (``fault:17``,
  ``fault:18``) are added together under its name (``fault``)
- source information: ``source_info`` and ``source_data`` tables with
  the number of contexts, ruptures and the computation time per
  source

As in the classical calculator, the hazard curves are probabilities of
exceedence in the investigation time, :math:`1 - \exp(-\lambda\,T)`
with :math:`\lambda` the annual rate and :math:`T` the
``investigation_time``, and the hazard maps refer to the ``poes`` in
that time (or to the ``return_periods``). With
``investigation_time = 1.0`` the curves are close to the annual rates
where these are small. ``mean_rates_by_src`` always contains annual
rates.

Caveats
--------

- only sources that reach (almost) the surface contribute to the
  hazard: a source with no rupture having the top edge within
  ``surface_rupture_depth_tolerance_km`` is blind and is ignored, so
  the calculator is meant for active, shallow faulting sources
- groups of mutually exclusive sources or ruptures
  (``src_interdep="mutex"`` or ``rup_interdep="mutex"``) and clusters of
  sources (``cluster="true"``) are not supported and are rejected
- the probability of surface rupture is the business of the primary
  surface-rupture model alone: do not correct the magnitude-frequency
  distribution of a floating source for the buried float positions,
  the engine already assigns their rate to the positions at the surface
- the displacement models are empirical regressions calibrated on
  specific datasets and faulting styles (see the tables below); a
  model should be applied only to sources with a compatible
  faulting style
- aggregate-definition primary displacement models (e.g.
  ``LavrentiadisAbrahamson2023PrimaryFDAggregate``) already include the
  distributed contribution in the principal term, so the distributed
  bucket is not added on top of them
- some models (e.g. ``ChiouEtAl2025PrimaryFD``) require the fault trace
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

The class names follow the naming of the GSIMs: ``<Surname><Year>`` for
one author, ``<Surname1><Surname2><Year>`` for two authors and
``<FirstSurname>EtAl<Year>`` for three or more, followed by the
component (``PrimarySR``, ``PrimaryFD``, ``SecondarySR`` or
``SecondaryFD``). The names used in earlier versions (for instance
``Youngs2003PrimarySR``, ``WC1993PrimarySR``,
``Lavrentiadis2023PrimaryFD_aggregate``) are still accepted, with a
deprecation warning, during a transition period: they will be removed in a
future version, so new inputs should use the new names only.
``Petersen2011SecondarySR_default`` is replaced by
``PetersenEtAl2011SecondarySR``, whose default ``version`` is the same.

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
   * - ``WellsCoppersmith1993PrimarySR``
     - Wells & Coppersmith (1993), SRL 64(1), 54
     - all
     - magnitude-only logistic model
   * - ``YoungsEtAl2003PrimarySR``
     - Youngs et al. (2003), Earthq. Spectra 19(1)
     - ``style = "normal"`` or ``"all"``
     - normal-faulting subset or worldwide dataset
   * - ``MossRoss2011PrimarySR``
     - Moss & Ross (2011), BSSA 101(4)
     - reverse
     - 
   * - ``MossEtAl2013PrimarySR``
     - Moss et al. (2013), SRL 84(3)
     - all
     - depends on the site vs30
   * - ``TakaoEtAl2013PrimarySR``
     - Takao et al. (2013), JJAEE 9(2)
     - reverse, strike-slip
     - calibrated on Japanese earthquakes
   * - ``PizzaEtAl2023PrimarySR``
     - Pizza et al. (2023), BSSA 113(5)
     - all
     - coefficients per faulting style
   * - ``YangEtAl2021PrimarySR``
     - Yang et al. (2021)
     - reverse
     - Australian stable continental region, 4 <= Mw <= 6.6
   * - ``MammarellaEtAl2024PrimarySR``
     - Mammarella et al. (2024)
     - all (from the rake)
     - evaluated with the dip and the lower seismogenic depth of each
       source, and a magnitude-scaling relation; ``dip_mu``,
       ``seismothickness`` or ``Zs_mu`` in the branch override the
       sources (with a warning)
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
   * - ``YoungsEtAl2003PrimaryFD``
     - Youngs et al. (2003), Earthq. Spectra 19(1)
     - normal
     - vertical component; parameter ``norm_disp_type`` = AD or MD
   * - ``MossRoss2011PrimaryFD``
     - Moss & Ross (2011), BSSA 101(4)
     - reverse
     - principal
   * - ``TakaoEtAl2013PrimaryFD``
     - Takao et al. (2013), JJAEE 9(2)
     - reverse, strike-slip
     - principal; lognormal, parameter ``n_sigma``
   * - ``PetersenEtAl2011PrimaryFD``
     - Petersen et al. (2011), BSSA 101(2)
     - strike-slip
     - principal, lateral component
   * - ``MossEtAl2022PrimaryFD``
     - Moss et al. (2022)
     - reverse
     - principal; AD or MD scaling
   * - ``MossEtAl2024PrimaryFD``
     - Moss et al. (2024)
     - reverse
     - principal; parameter ``source`` (e.g. GIRS)
   * - ``LavrentiadisAbrahamson2023PrimaryFDSumOfPrincipal``
     - Lavrentiadis & Abrahamson (2023), Earthq. Spectra 41(4)
     - normal, reverse, strike-slip
     - sum-of-principal
   * - ``LavrentiadisAbrahamson2023PrimaryFDAggregate``
     - Lavrentiadis & Abrahamson (2023), Earthq. Spectra 41(4)
     - normal, reverse, strike-slip
     - aggregate: includes the distributed contribution
   * - ``KuehnEtAl2024PrimaryFD``
     - Kuehn et al. (2024)
     - normal, reverse, strike-slip
     - aggregate; optional epistemic sampling
   * - ``ChiouEtAl2025PrimaryFD``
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
   * - ``YoungsEtAl2003SecondarySR``
     - Youngs et al. (2003), Earthq. Spectra 19(1)
     - all
     - parameter ``version``
   * - ``PetersenEtAl2011SecondarySR``
     - Petersen et al. (2011), BSSA 101(2)
     - strike-slip
     - parameter ``pixel_size`` (m)
   * - ``TakaoEtAl2013SecondarySR``
     - Takao et al. (2013), JJAEE 9(2)
     - reverse, strike-slip
     - 
   * - ``TakaoEtAl2014SecondarySR``
     - Takao et al. (2014)
     - reverse, strike-slip
     - 
   * - ``FerrarioLivio2021SecondarySR``
     - Ferrario & Livio (2021)
     - normal
     - 
   * - ``RodriguezPadillaOskin2023SecondarySR``
     - Rodriguez Padilla & Oskin (2023)
     - strike-slip
     - 
   * - ``MossEtAl2022SecondarySR``
     - Moss et al. (2022)
     - reverse
     - parameter ``method``
   * - ``VisiniEtAl2025SecondarySR``
     - Visini et al. (2025)
     - normal, reverse
     - combined A/B/C pipeline with ``VisiniEtAl2025SecondaryFD``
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
   * - ``YoungsEtAl2003SecondaryFD``
     - Youngs et al. (2003), Earthq. Spectra 19(1)
     - normal
     - vertical component
   * - ``PetersenEtAl2011SecondaryFD``
     - Petersen et al. (2011), BSSA 101(2)
     - strike-slip
     - lateral component
   * - ``TakaoEtAl2013SecondaryFD``
     - Takao et al. (2013), JJAEE 9(2)
     - reverse, strike-slip
     - 
   * - ``TakaoEtAl2016SecondaryFD``
     - Takao et al. (2016), JJAEE 16(2)
     - reverse, strike-slip
     - parameter ``case`` (1 or 2, Table 1)
   * - ``MossEtAl2022SecondaryFD``
     - Moss et al. (2022)
     - reverse
     - parameter ``method``
   * - ``VisiniEtAl2025SecondaryFD``
     - Visini et al. (2025)
     - normal, reverse
     - combined A/B/C pipeline with ``VisiniEtAl2025SecondarySR``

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
