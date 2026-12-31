Release notes v3.27
===================

With about 600 pull requests, version 3.27 is our largest release to
date in terms of new capabilities, performance improvements, and bug fixes.

The complete set of changes is listed in the changelog:

https://github.com/gem/oq-engine/blob/master/debian/changelog

Users who do not need the latest features and models may want to stay with
the LTS release, currently at version 3.23.5.

# Hazard

## Logic trees: new features and optimizations

Two new kinds of logic trees have been introduced: site amplification
logic trees (by [Christopher Brooks](https://github.com/CB-quakemodel)) 
and probabilistic fault displacement logic trees 
(by [Yen-Shin Chen](https://github.com/vup1120)).

Site amplification logic trees are documented in
[Site model inputs](https://docs.openquake.org/oq-engine/master/manual/user-guide/inputs/site-model-inputs.html#amplification-logic-trees).
Test cases 26 and 27 in `qa_tests_data/logictree` demonstrate their use.

Probabilistic fault displacement logic trees are documented in
[Probabilistic fault displacement](https://docs.openquake.org/oq-engine/master/manual/user-guide/advanced/probabilistic-fault-displacement.html).
The `demos/hazard/DisplacementPSHA` demo exercises the new probabilistic
fault-displacement calculator. Use it with
`calculation_mode = displacement` and the required
`pfd_logic_tree_file`, which selects from a library of 35 primary and
secondary rupture and displacement models contributed by 
[Yen-Shin Chen](https://github.com/vup1120).

Both types of logic trees are new and should currently be considered
experimental.

Two new source logic-tree uncertainties have been added to regular logic trees:

- `minMagGRAbsolute` replaces the minimum magnitude of a truncated Gutenberg–Richter MFD
- `multiMFDAbsolute` replaces the MFDs of all points in a multi-point source.

There are also three new uncertainties specific to a project for BCHydro:

- `recurSet` selects the recurrence model and maximum magnitude
- `recurRow` selects recurrence parameters, such as b-value, reference magnitude, and rate
- `rateSplit` sets how the rate is divided between background and fault sources.

A major optimization now handles logic trees that generate variations of
a base source with different magnitude-frequency distributions. This
case is extremely common in site-specific analyses. Thanks to the BCHydro
project, the engine handles this efficiently, with a measured 60-fold
speedup.

We also removed a limitation of the previous implementation that made it
impossible to run calculations with variant sources and too many
realizations (approximately more than 60,000 realizations).

The internals of the classical calculator and the logic tree
management are now documented in [Management of the uncertainties](
https://docs.openquake.org/oq-engine/master/manual/user-guide/advanced/classical-internals.html#management-of-the-uncertainties).

The engine is able to detect models where variant sources are
treated inefficiently and issue a warning. The warning suggests running
`oq check_input job.ini --optimize`, which rewrites the source models and
logic tree files so the variant-source optimization can be applied. This makes
little difference for the GEM Mosaic models, but it can have a large
effect elsewhere. For example, the optimization speeds up a French model
used by EDF by a factor of 32.

As a consequence of the changes, for event-based calculations with variant
sources the sampled events may differ from previous versions, even with
the same `random_seed`, while remaining statistically consistent.

## Classical PSHA: performance improvements

We revisited the `ps_grid_spacing` optimization. It is now much more
precise—about an order of magnitude more precise—and often faster.
Maximum errors of around 10%, which were relatively common before, are
now below 1%.

We now use a fixed global grid, avoiding a bug that caused distant sources
to change results for nearby sources. `ps_grid_spacing` can also be used
with `disagg_by_src`; previously, it could not.

A new command, `oq engine --calibrate job.ini`, automatically determines
the best combination of `ps_grid_spacing` and `pointsource_distance`.
A new section in the documentation explains the
[performance approximations](https://docs.openquake.org/oq-engine/master/manual/user-guide/advanced/performance-approximations.html).

We introduced a few job parameters useful for debugging and performance work:

- `filter_sourcecodes` (keep only sources with the specified codes)
- `keep_rupdata` (set it to false to avoid storing rupture data when there
  are few sites)

Reading large source models, building contexts, evaluating PoEs, and
distributing tasks have been optimized. The area-source
discretization is up to 4.8 times faster. For example, building the
composite source model of AUS is now more than three times faster than
before. The preclassical phase of large calculations is generally faster,
despite the additional calibration phase.

The context arrays are now passed to the GMPEs in chunks of at most 10,000
rows. This keeps the arrays in the processor's L2 cache and can make a
significant difference. For instance, in the Tonga model, the
*computing mean_std* operation became five times faster.

The engine now records the number of contexts in the `nctxs` dataset and
provides the `oq show context_reduction` view, which displays the
reduction factors due to gridding, `pointsource_distance`
and the variant-sources optimization.

Other performance improvements include faster Joyner-Boore distances for
2D meshes (about four times faster in the Alaska model), an improved
source-weighting algorithm, parallel hazard-curve building even with few
sites, and a `save_rates` phase that is 200 times faster in BCHydro-style
calculations.

Finally, classical calculations now use much less memory for
nonparametric sources with gridded ruptures. These are saved in the
datastore as arrays instead of pickles, using about three times less
memory.

## Global Stochastic Event Set

Global SES rupture IDs are now unique across models (note that
existing SES.hdf5 files must be regenerated).

The `gmf_data` exporter now handles filtered events and writes
the correct event IDs.

Importing ground-motion fields from several HDF5 files now keeps the event
IDs distinct. Previously, different earthquakes could get the same ID when
the files contained only some of the events.

Moreover, the site IDs are now remapped correctly and the ground motion is no
longer lost at the sites missing from the previous files.

Exports and inspection commands now correctly handle each model's
realizations and logic-tree views.

## Hazardlib

[Amir Banimahd](https://github.com/banimahd) contributed the 
Banimahd et al. (2026) ground-motion model for Türkiye.

`SungEtAl2022NonErgodic` is an experimental implementation of the
Sung et al. (2022) ground-motion model for France. It reads site-specific
adjustments from an HDF5 file and can use either the posterior mean or a
sampled realization of the adjustment field.

[Savas Ceylan](https://github.com/sceylan) contributed period-selectable 
Swiss site-specific SA corrections, which can be applied with `ModifiableGMPE`;
only the site columns for the selected periods are required.

The Novakovic et al. (2018) model is available for induced seismicity.

The Campbell and Bozorgnia (2019) CAV and IA model has been moved to its
own module. This also fixes a units error: CAV is now returned in g-sec
rather than m/s. Thanks to [Ozan Bilal](https://github.com/ozanbilal) 
and [Kyle Smith](https://github.com/kslytherin) for reporting it.

CampbellBozorgnia models now apply the epistemic adjustment
correctly. Thanks to [Claudio Schill](https://github.com/claudio525)
for the report. The same contributor fixed the adjustment `sigma_mu_epsilon` for
magnitudes below 5 in the models `AbrahamsonEtAl2014`, `BooreEtAl2014`,
`CampbellBozorgnia2014`, `ChiouYoungs2014` and `Bradley2013`, which were using
the value for magnitudes above 7. For small magnitudes the change can exceed
30%.

The basin term of `CampbellBozorgnia2014` was wrong with
`usgs_basin_scaling`, in some cases by more than a factor of 2. Thanks to
[Mohsen Kohrangi](https://github.com/Mohsen-Kohrangi) for the report and the
correction.

The `GridAdjustedGMPE` ground motion model now supports epsilon
scaling, allowing users to specify the epsilon used by the
adjustment. Ray tracing for grid-adjusted models has also been
substantially accelerated (more than 10x) and uses less memory.

The Allen (2022) model now checks whether Vs30 values are in its
calibrated range of 220-800 m/s (thanks to [Anthony Carapetis](https://github.com/acarapetis)). 
The default (`vs30_strict=true`) raises an error for out-of-range values;
`vs30_strict=false` clamps them to the calibrated range.

The US NSHM variant of the CEUS nonlinear site term now includes the Vs30
floor (200 m/s) and rock PGA cap (1 g) described by Powers et
al. (2026).

The ASK14 model supports an aftershock term. For ruptures marked as
aftershocks in a `delta_rates` CSV file, users can specify the centroid
Joyner-Boore distance (`Crjb`) used by that term.

The CanadaSHM6 hard-rock correction now uses the actual Vs30 values.
Previously, the code passed the `vs30_ge1100` boolean mask instead of
Vs30 values, so hard-rock sites were corrected as if Vs30 were 1 m/s.

We fixed the ACME 2019 models' total sigma and interpolation.

The Bayless and Abrahamson (2018) model now corrects high-frequency
total sigma and missing mean predictions near 24 Hz. It applies the
missing smoothing step to the nonlinear site term and interpolates the
computed log EAS and standard deviations for off-grid frequencies.

The `horiz_comp_to` job parameter converts horizontal components to
targets such as geometric mean, RotD50, and RotD100, using the ratios
tabulated by Beyer & Bommer (2006) and Boore & Kishida (2017). The old
`horiz_comp_to_geom_mean` boolean is still accepted as an alias for
`horiz_comp_to = geometric_mean`, but it should be considered deprecated.

The conversion to the geometric mean has changed for the models predicting
GMRotI50, such as `PezeshkEtAl2011NEHRPBC`, since the engine was using the ratio
of a different component. The change is small (-1.9% in our test).

Planar rupture contexts now supply the closest-point coordinates
requested by ground-motion models, including the combined `clon_clat`
parameter used by the nonergodic Zhao et al. (2016) slab model.

The new `dip_spacing = inferred` setting for simple fault sources adjusts
the rupture mesh spacing to fit the fault width. The default,
`dip_spacing = mesh_spacing`, keeps the rupture mesh spacing unchanged.

The piecewise linear magnitude-dependent rupture aspect ratio can now
use more than two entries, which is useful for approximating a generic
aspect-ratio function.

Kite fault surface geometry calculations have been corrected and made
more robust. The regression cases showed minor changes in Türkiye.

The GC2 distances have been corrected for bent fault traces that have to be
reversed: the lengths of the segments were not reversed with the vertices.

The Joyner-Boore distances from ruptures with a 2D mesh can change by a few
meters for sites within 40 km, due to the new and faster algorithm.

Simple fault rupture floating now preserves the intended weights of the
hypocentral depth distribution.

Area, point and multi-point sources now discard the hypocentral depths outside
the seismogenic layer and renormalise the remaining weights. This changes the
hazard of the models containing such depths.

The signature of the `MultiPointSource` class has been changed to be
consistent with all the other parametric sources. If your code
uses the old signature, you will get a very clear error message
explaining which arguments have to be swapped.

`TaperedGRMFD` now uses the moment–magnitude constant `c_val` consistently
when tapering occurrence rates and constructing a distribution from a
moment rate. Thanks to [Chen-Yang Su](https://github.com/chenyangsu).

The total moment rate of `TruncatedGRMFD` was wrong by a factor of 2.3 for a
b-value of exactly 1.5. This affected the source logic-tree uncertainty
`bGRRelative` for sources with b-value starting from 1.5 or arriving at 1.5.
Thanks to Xiang Li for reporting it.

A systematic review of the ground-motion models found several bugs, most of
them fixed by [Christopher Brooks](https://github.com/CB-quakemodel). The
results change as follows.

Mean values:

- `ParkerEtAl2020`: the basin term mixed metres and kilometres for `z2pt5`.
  The change affects the variants for Cascadia and Japan, including the ones
  in the 2022 New Zealand model. In the 2023 US model the long-period motion
  was underestimated in deep basins, such as the Seattle basin. Moreover,
  `sigma_mu_epsilon` no longer changes PGV, for which the adjustment is not
  defined
- `YenierAtkinson2015BSSA` and `YenierAtkinson2015ACME2019`: the nonlinear
  site term used a PGA on rock computed with the wrong coefficients
- `AtkinsonBoore2006Modified2011`: same issue, with small differences (up to
  about 10%) for Vs30 below 760 m/s
- `EMME24BB_*`: the site term was applied before the scaling factors of the
  backbone model instead of after. The change can reach 50%
- `EasternCan15Low`, `EasternCan15Mid` and `EasternCan15Upp`: the depth used
  for the small magnitudes was also applied to the large ones
- `ChaoEtAl2020SSlab`: the finite-fault term ignored the magnitude scaling
  above magnitude 7.1
- `HassaniAtkinson2018`: the site term mixed base-10 and natural logarithms
- `BaylessSomerville2024`: the basin term mixed metres and kilometres for
  `z1pt0`
- `YoungsEtAl1997` and `AtkinsonBoore2003`: SA(4.0) on rock was far too low;
  `ToroEtAl2002`: SA(3.0) and SA(4.0) were scaled incorrectly
- `ArtetaEtAl2023_Vs30`: now uses `rrup` instead of `rhypo`
- `Bradley2013bChchMaps`: wrong site terms in the Christchurch business
  district
- `TusaLanger2016RepiBA08DE`: typo in a coefficient for SA(0.2) on soil
  class D
- `SabettaPugliese1996`: PGV was about 1000 times too small
- NSHMP 2008 variants of `AtkinsonBoore2006`: PGV was capped at 1.5 cm/s
- `MegawatiEtAl2003`, `DowrickRhoades2005`, `Zhang_Zhao2005Crust` and
  `SgobbaEtAl2020`: the value of one site or rupture could be used for all
  the others computed together
- `YuEtAl2013Ms` and its variants: ruptures of different magnitudes computed
  together all used the magnitude of the last one
- `TromansEtAl2019`: with several IMTs, the adjustments of each IMT were
  applied to all of them
- `AbrahamsonSilva1997`: PGA depended on the order of the IMTs. Engine
  calculations were not affected, since there the IMTs are sorted

Standard deviations:

- `WangEtAl2025`: the total sigma for small and large magnitudes was about 8
  or 9 instead of 1.2
- `BindiEtAl2011Rhypo`: the total sigma is now 0.710, as published, instead
  of 0.437
- `McVerry2006ChchAdditionalSigma`: the additional sigma was ignored
- `ShahjoueiPezeshk2016`: the coefficients of PGA and PGV were swapped (by
  [Mikhail Nezhinsky](https://github.com/Nezhinskiy))
- `GridAdjustedGMPE`: replacing the sigma set it to zero outside the grid
- `MacedoEtAl2019`: tau and phi are no longer invented when the underlying
  model provides only the total sigma
- `WongEtAl2022`: the sigma for PGV was zero, causing an error

`GmpeIndirectAvgSA` could return random values, since it was using
uninitialized memory, and `AkkarCorrelationModel` interpolated the
correlations incorrectly between the tabulated periods.

`NGAEastUSGSGMPE` now applies the sediment-depth scaling only where
`z_sed_scaling` is set, even if other branches of the logic tree set it.

Some models are now stricter: `TusaLanger2016` rejects sites of the
unsupported class C at Vs30 = 180 m/s, and the ESHM20 subduction models
reject invalid parameters for the backarc taper instead of ignoring them or
returning NaNs.

## Bug fixes

Default GSIM logic-tree weights are now applied to IMTs without an explicit
IMT-specific weight, fixing a long standing regression in Canada's national hazard
model. Thanks to Mathieu Primeau for reporting the issue.
Moreover, IMT-dependent logic-tree weights are now used correctly when computing
hazard-curve statistics.

The logic-tree uncertainties on the magnitude and the b-value were ignored
for multi-point sources with more than 1000 points. For instance, some hazard
curves for West Africa change by 2.5%.

The `applyToSources` option was ignored for different sources sharing the
same ID in different source models. The change is below 1% on the quantiles
for the Arabian Peninsula.

The `mean_rates_by_src` output now uses the weights of each IMT, when they
are IMT-dependent, and the mean rate distribution no longer uses the
weights of the wrong ground-motion model.

Mean curves computed with `use_rates` are now correct when a probability of
exceedance rounds to 1.0, which happens for integrated rates above about 37,
and when rates are below 1E-12. The engine used to convert the probabilities
to rates and back, which turned such rates into 100 or into zero. The mean
is now computed directly from the rates.

Atomic groups are computed for every site label, and disaggregation
retains ruptures from all groups. Those bugs affected the USA and
Japan model, but the numeric differences are minor.

Disaggregation calculations had a bug in mean-curve realization ranking.
It did not affect Global Hazard Mosaic results: the GHM uses the fast
mean path, while the bug affected the slow mean path.

A missing normalization factor in conditional-spectrum calculations has
been added.

Setting `maximum_rupture_depth` now discards deeper ruptures without
raising an assertion error.

Requests for quantile hazard maps without mean outputs no longer cause
crashes.

Postclassical and fast-mean calculations no longer crash on hazard chunks
with no sites.

The ASCE7 postprocessors no longer crash when the source logic tree has
different realization counts or when an IMT has no deterministic source.

The deterministic MCE sigmas are now combined in quadrature, and GSIM
weights are matched to the actual source groups. Together, these
corrections change AELO MCE results, including a 34% increase in PGA for
PAC and a 0.8% increase in KOR in the regression cases.

AELO calculations setting `reference_vs30_value` together with a
`site_model_file` now raise an error. Previously, the parameters in the site
model were silently ignored.

Site-model association respects a job-file `z1pt4` override when using
`sites_csv` and reports missing required site parameters instead of
silently producing zero hazard.

Event-based rupture extraction (`get_ebruptures`) now reads each
rupture's tectonic region type from its own source group. Previously, it
used the first TRT for all ruptures.

The error message "too many potential logic tree paths" now explains
when `use_rates` can help.

With `infer_occur_rates = true`, the investigation time was counted twice
for multi-fault ruptures: the rates inferred from the probabilities of
zero occurrences were multiplied by the investigation time again. The
results were wrong for any investigation time other than 1 year. Thanks to
[Yen-Shin Chen](https://github.com/vup1120) for reporting the issue
(oq-engine#12256).

## Other

The Hazard Modeller's Toolkit (HMTK) is no longer bundled with the
engine, since it has been moved into the OpenQuake Model
Building Toolkit (OQ-MBTK).

# Correlation models and conditioned GMFs

The correlation models have been reorganized into a common library, with
one module per model and backward-compatible legacy imports. The
`oq info correlation` command lists the available models by type and
name. The new or newly enabled models include:

- Baker and Bradley (2017) empirical cross-IMT correlation;
- Du and Ning (2021) within-event joint spatial and cross-IMT
  correlation;
- Wang and Du (2013) joint spatial and cross-IMT correlation;
- Markhvida et al. (2018) joint spatial and cross-IMT correlation;
- Schiappapietra et al. and Aldea et al. (2022) within-event spatial
  correlation;
- Monteiro et al. (2026) within-event joint spatial and cross-IMT
  correlation;
- Loth and Baker (2013) joint spatial and cross-IMT correlation, with
  circulant embedding;
- Abrahamson et al. (2014) between-event and within-event cross-IMT
  correlation for PGA-SA-PGV.

The conditioned GMF calculator now supports memory-efficient circulant
embedding on large regular grids, local Kriging for off-grid stations,
and scalable station-conditioned correlated GMF calculations.

**The results of conditioned GMF calculations with several IMTs change**, in
some cases a lot: the mean and the standard deviations of the first IMT were
used for all the others. Moreover, the
uncertainties of the stations are now assigned correctly, and the PGV
observations are taken into account if the models support PGV.
Thanks to Jia-Sheng Hung for reporting the first issue.

The correlations of PGA in the Baker and Jayaram (2008) model are now computed
at a period of 0.01 seconds instead of 0. The conditional spectra change by
less than 1%.

The `correlation_strategy` parameter selects either
`cholesky_decomposition` or `circulant_embedding`. In impact mode, it is
set automatically to `circulant_embedding`.

The correlation parameters have been renamed to distinguish the residual
component. `ground_motion_correlation_model` and
`ground_motion_correlation_params` are now
`within_event_correlation_model` and `within_event_correlation_params`.
The `cross_correlation` parameter has been replaced by
`between_event_correlation_model` or, for the conditional spectrum,
`total_residual_correlation_model`. The old names are still accepted for
compatibility, but new job files should use the new names.

Finally, [Savvinos Aristeidou](https://github.com/Savvinos-Aristeidou) contributed
the Aristeidou et al. (2025) cross-IMT correlation model for total
residuals, based on artificial neural networks. It complements the
Aristeidou et al. (2024) ground-motion model and supports SA, Sa_avg2,
Sa_avg3, FIV3, PGA, PGV, RSD575 and RSD595.

# Risk: new features

Scenario damage calculations can treat tsunami as an independent peril.

Connectivity calculations support infrastructure interdependencies
through a postprocessor. The feature is experimental and not
documented yet, but there is an example under
`openquake/qa_tests_data/infrastructure_risk/interdependencies`. The
interdependencies analysis requires `aggregate_by = id` in both the
parent and the child calculation, since the assets are identified by
their index.

When `time_event` is not specified, scenario risk calculations now
compute occupant and injury losses for whichever of the day, night,
transit, and average periods are present in the exposure. If you want
the old behaviour, set `time_event = avg`. Some outputs use `occupants_avg`
instead of `occupants` for the average occupancy losses.

The engine supports regular UTM site grids prepared from exposure data,
site CSV files, or scenario ruptures. This is crucial for
circulant-embedding calculations and is implemented by
`oq prepare_site_model`.

The impact API can provide authorized users with provenance information
about the scientific model repositories used to build the global
exposure. Impact calculations can generate multi-page country reports
with `make_impact_reports = true`. The report includes the input `notes`
and the selected time of day, specified with the `report_time_event`
parameter. The impact form defaults to a `region_grid_spacing` of 1 km.

The results of impact calculations change with respect to the previous version:
the ground-motion fields are now spatially correlated, and the default
maximum distance and truncation level depend on the magnitude, going from
50 km and 0 for magnitudes up to 5.5 to 300 km and 3 above 7.5.

# Risk: new optimizations and fixes

Scenario damage calculations can use JMA intensity in fragility functions
when importing ground-motion fields. Contributed by
[Jordan Goh](https://github.com/jordecoder).

One change doubled the speed of Global Risk Model calculations:
vectorizing random-number generation for unique events (the `rng.beta` function).
This operation had been the main performance bottleneck.

Event-based risk calculations now split the assets by region and not by
taxonomy. As a consequence, the random numbers are slightly different and so
are the losses, while remaining statistically consistent.

Scenario aggregate risk quantiles are now correctly computed from the
total portfolio losses per event.

Scenario risk calculations with a `rupture_dict`, a `region_grid_spacing`,
a site model and an exposure now compute the ground-motion fields with
the site parameters of the site model. Previously the default site
parameters were used, giving wrong losses or no losses at all.

The job.zip exported from a calculation with a `region_grid_spacing` now
reruns on the same sites. Previously the rerun inferred a different grid
from the exported exposure.

Damage calculations now handle multiple loss types and
perils without overstating undamaged buildings or producing incorrect
building counts.

Fully correlated losses are combined correctly across
taxonomies and exposure chunks.

Average losses are now assigned to the correct realization, and exceeding
`avg_losses_max` with `collect_rlzs=false` raises an error as expected.

Aggregate loss curve statistics now preserve the weights of realizations
with zero losses, producing correct weighted quantiles. Contributed by
[Johnny Kao](https://github.com/Johnny-Kao).

Scenario risk quantiles now give realizations their full weight at zero
loss when they have no recorded losses for a given aggregation group
and loss type.

Classical risk handles assets of different taxonomies at the same site
without misplacing their loss curves or average losses.

Classical risk now combines the loss curves correctly when a taxonomy is
mapped to several vulnerability functions with different loss ratios.
Previously, probabilities referring to different losses were averaged
together. Contributed by [Johnny Kao](https://github.com/Johnny-Kao).

The benefit-cost ratios computed by `classical_bcr` no longer depend on the
investigation time: the losses over the whole investigation time were treated
as annual losses. **The ratios can change a lot**: in a test with an
investigation time of 50 years a ratio goes from 2.94 to 0.068. Contributed by
[Johnny Kao](https://github.com/Johnny-Kao). Moreover, `classical_bcr` no
longer fails when a taxonomy is mapped to several risk models.

In reinsurance calculations, the deductible and the limit of a treaty (or its
`max_cession_event`) are now applied once per event. Previously, when the
policies under a treaty were also covered by different CatXL treaties, they
were applied several times and the limit could be exceeded. Contributed by
[Carroll Guertin](https://github.com/carrollco).

The average connectivity losses of event-based calculations with full
enumeration are no longer infinite or NaN. Contributed by
[Mayar Ariss](https://github.com/mayar-ariss).

ShakeMap `grid.xml` values are now treated as medians. Previously they
were treated as arithmetic means, causing an inappropriate mean-to-median
conversion before generating ground-motion fields.

Extracting `losses_by_site` no longer fails in rupture-based calculations,
such as OQImpact runs, where some of the grid sites have no assets.

Computing the loss curves is faster and needs much less memory when only a
few events cause losses. Classical risk calculations and conditioned
ground-motion fields also need less memory. Contributed by
[Johnny Kao](https://github.com/Johnny-Kao).

# IT

## OQ commands

- `oq -v` now returns the Git hash in development installations
- `oq engine --param` now accepts space-separated `name=value`
  pairs, matching `oq run --param`, instead of comma-separated pairs
- `oq engine --make-report` now generates a Markdown report instead of an
  HTML report
- `oq show rlz` now pairs branches with their uncertainty types
- `oq info logic_trees` lists the available logic tree classes
- `oq show usignatures` displays the uncertainty signatures of a calculation
- `oq check_input` command prints uncertainty signatures and
  logic tree core size without running the calculation
- `oq extract agg_losses` works when calculations are aggregated by ID
  and reports the correct `site_id` tags
- The `avg_gmf` extractor omits zero values by default. Set
  `filter_zeros=0` to retain them; the CSV exporter does this to keep site
  rows aligned across IMTs.
- `oq sample` can now manage ESRI `.asc` files and reduce SES HDF5 files.
- `oq compare workflow` compares the mean hazard maps of a workflow
  with exported CSV files
- `oq mosaic run_site` accepts several vs30 values, for instance
  `--vs30 260,365,530`. The option now overrides the `vs30` column of the
  CSV file
- The ASCE 7 and ASCE 41 outputs both contain the `custom_site_id`, so they
  can be matched site by site

## WebUI

The WebUI calculation list is now paginated (10 items by default,
configurable with `CALC_LIST_PAGE_SIZE`).

Extracted HTML tables can be sorted by column.

The WebUI has a "Download zip" button.

The WebUI supports sharing and unsharing jobs through a Django
permission. Authorized job owners can share their jobs with other users,
while level-2 users cannot share or unshare jobs they do not own.

The WebUI now uses Django 5.2 LTS and django-cookie-consent 1.0.
On Red Hat Enterprise Linux 8 and its derivatives, this Django version
requires SQLite 3.31 or newer.

The security of the WebUI has been improved by
[Paolo Tormene](https://github.com/ptormene). **Some server installations
must be reconfigured when upgrading**:

- if authentication is enabled, the WebUI does not start unless
  `ALLOWED_HOSTS` lists the host names of the server. It can be set in
  `local_settings.py` or with the environment variable `OQ_ALLOWED_HOSTS`
- the internal API is closed unless an `authkey` is set in the `[webapi]`
  section of `openquake.cfg`; the old default `changeme` is no longer valid.
  Server installations do not start without a key. `install.py` generates
  it; otherwise, set it by hand or with `OQ_API_KEY`

Moreover:

- the jobs submitted via the WebUI can read only the uploaded files
- the log, the outputs and the datastore of a job are accessible only to the
  users allowed to see that job
- level-0 users cannot submit AELO calculations
- running jobs must be aborted before being removed

## Other IT

We upgraded numpy to version 2.4.6, SciPy to version 1.17.1, Numba to
version 0.67.0, GDAL to version 3.13.1, GeoPandas to 1.1.4, and pyogrio
to version 0.12.1, along with other libraries, to include the latest
security fixes.

If a large ZeroMQ packet is lost under high throughput, the calculation
now fails with a clear error instead of hanging indefinitely.

In zmq and slurm clusters the messages between the nodes are now signed, with
a key derived from the `authkey` in `openquake.cfg` (zmq) or stored in
`$OQ_DATADIR/zmq.key` (slurm). On a single machine, the port receiving the
results of the tasks is no longer reachable from the network.

Computing the checksum of large input files no longer requires reading them
entirely in memory. Contributed by
[Johnny Kao](https://github.com/Johnny-Kao).

The repository now includes an AI contribution policy in `AI_POLICY.md`.
This is the first release of the engine to make heavy usage of AI tools
for discovering bugs, refactoring and optimizing existing code and
implementing new features.
