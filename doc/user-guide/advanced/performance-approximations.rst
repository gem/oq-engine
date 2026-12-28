.. _performance-approximations:

Performance Approximations
==========================

The engine implements a few approximations to speed up the classical calculations: the point source gridding,
the ``pointsource_distance`` approximation, the choice of the ``ps_grid_spacing``, the ``magnitude_rounding``
approximation, plus the variant sources optimization, which does not change the results. This page describes them,
shows how to measure their effect and gives a worked example.

.. _point-source-gridding:

The point source gridding approximation
---------------------------------------

WARNING: *the point source gridding approximation is used only in classical calculations, not in event based calculations!*

Most hazard calculations are dominated by distributed seismicity, i.e. area sources and multipoint sources that for the 
engine are just regular point sources. In such situations the parameter governing the performance is the grid spacing: 
a calculation with a grid spacing of 50 km produces 25 times less ruptures and it is expected to be 25 times faster 
than a calculation with a grid spacing of 10 km.

The *point source gridding approximation* is a smart way of raising the grid spacing without losing too much precision 
and without losing too much performance.

The idea is two use two kinds of point sources: the original ones and a set of “effective” ones (instances of the class 
``CollapsedPointSource``) that essentially are the original sources averaged on a larger grid, determined by the parameter 
``ps_grid_spacing``.

The plot below should give the idea, the points being the original sources and the squares with ~25 sources each being 
associated to the collapsed sources:

.. figure:: _images/gridding.png

For distant sites it is possible to use the large grid (i.e. the CollapsePointSources) without losing much precision, 
while for close points the original sources must be used.

The engine uses the parameter ``pointsource_distance`` to determine when to use the original sources and when to use
the collapsed sources, as explained in the next section.

If the ``maximum_distance`` has a value of 500 km and the ``pointsource_distance`` a value of 50 km, then
(50/500)^2 = 1% of the sites will be close and 99% of the sites will be far. Therefore you will be able to use the
collapsed sources for 99% of the sites and a huge speedup is to be expected (in reality things are a bit more
complicated, since the engine also considers the fact that ruptures have a finite size, but you get the idea).

Sources with different depths are never collapsed together.

.. _pointsource-distance:

The pointsource_distance approximation
--------------------------------------

A point source generates several ruptures for each magnitude, one for each nodal plane and hypocenter. For the sites
far from the source the differences between them are small, so the engine uses a single *mean rupture* for each
magnitude, with the averaged *strike, dip, rake* and *depth* and the total occurrence rate. The approximation is used
in classical calculations, with or without gridding, for all kinds of point sources, including the ones coming from
the area sources and the multipoint sources.

A site is considered *far* from a source if its distance from the center of the source is larger than::

	size of the cell + pointsource_distance + radius of the largest rupture

- the *size of the cell* is the maximum distance between the center of the collapsed source and the original
  sources inside it; without gridding it is zero;
- the *radius of the largest rupture* is the one of the maximum magnitude of the source, limited to 50 km, otherwise
  for the sources with a rare magnitude 9 nearly all the sites would be close.

The distance is the same for all the magnitudes of the source. For the large ruptures (with a radius over 5 km, i.e.
around magnitude 6) the distance from the site depends on the strike even if the site is far. For this reason the
engine computes the distances for each strike and then averages them, giving more weight to the shorter ones, instead
of using a single mean rupture.

What happens for the *close* sites depends on the gridding:

- without gridding (``ps_grid_spacing = 0``) they use all the ruptures of the source;
- with gridding they use a grid with half of the spacing and half of the ``pointsource_distance``. The sites which are
  close also on that grid use a third grid, with a quarter of both, and only the sites close to the cells of the third
  grid use all the ruptures of the original sources.

For instance, with ``ps_grid_spacing = 30`` and ``pointsource_distance = 50`` the grids are the following:

+----------+--------------+----------------------+
| grid     | spacing (km) | pointsource_distance |
+==========+==============+======================+
| first    | 30           | 50                   |
+----------+--------------+----------------------+
| second   | 15           | 25                   |
+----------+--------------+----------------------+
| third    | 7.5          | 12.5                 |
+----------+--------------+----------------------+

Therefore the meaning of the parameter is different in the two cases. Without gridding, the ``pointsource_distance``
only controls the approximation on the nodal planes and hypocenters. With gridding, it also controls the approximation
on the positions of the sources, which is normally the most important one.

**Do not use a zero distance together with the gridding.** With ``pointsource_distance = 0`` the finer grids are not
used, so all the sites within the size of the cell plus the radius of the largest rupture use the original sources: the
calculation is less precise and normally not faster than with a distance of 25 km.

The finer grids are also not used, and the distances are not averaged over the strikes, if there are at most
``max_sites_disagg`` sites (by default 10), if the ``pointsource_distance`` depends on the magnitude and for the sources
modified by the source model logic tree. In such cases the ruptures with a radius over 50 km use their own radius to
determine the close sites.

*****************************************
Application: the performance.zip example
*****************************************

In order to give a concrete example, we ran the calculation https://downloads.openquake.org/jobs/performance.zip, which
has 107,775 sites, with different values of the parameters and without ``magnitude_rounding``, by using the current
engine (3.27) on a machine with 4 cores. The errors are the absolute differences in g in the hazard maps with respect
to the exact calculation (``ps_grid_spacing = 0`` and ``pointsource_distance = 1000``), with the relative differences in
parenthesis, on a sample of 1,078 sites and by considering only the values over 0.02 g. The maximum absolute error and
the maximum relative error can be at different sites:

+-----------------+----------------------+---------------------+----------------+-----------------+-------------------+
| ps_grid_spacing | pointsource_distance | total classical (s) | total time (s) | mean error (g)  | maximum error (g) |
+=================+======================+=====================+================+=================+===================+
| 0               | 100                  | 951                 | 274            | 0.00004 (0.10%) | 0.0001 (0.25%)    |
+-----------------+----------------------+---------------------+----------------+-----------------+-------------------+
| 45              | 75                   | 153                 | 64             | 0.0002 (0.36%)  | 0.0013 (3.1%)     |
+-----------------+----------------------+---------------------+----------------+-----------------+-------------------+
| 45              | 50                   | 110                 | 43             | 0.0003 (0.51%)  | 0.0030 (3.1%)     |
+-----------------+----------------------+---------------------+----------------+-----------------+-------------------+
| 45              | 25                   | 106                 | 44             | 0.0006 (0.82%)  | 0.0066 (3.6%)     |
+-----------------+----------------------+---------------------+----------------+-----------------+-------------------+
| 45              | 0                    | 134                 | 54             | 0.0009 (1.22%)  | 0.0089 (6.0%)     |
+-----------------+----------------------+---------------------+----------------+-----------------+-------------------+

The "total classical" time is the sum over all the workers. As you see:

- without gridding the results are nearly exact, but the calculation is much slower;
- with the gridding and a ``pointsource_distance`` of 50 km the "total classical" time is 8.6 times smaller, with a mean
  error of 0.0003 g (0.5%);
- there is no advantage in using a distance smaller than 50 km here: with 25 km the time is about the same and the error
  is larger, while with 0 km the calculation is both slower and less precise.

You can compare the hazard maps of two calculations with the command ``oq compare``, for instance::

	$ oq compare hmaps PGA <calc_id_1> <calc_id_2>

It should be noticed that if you have 100,000 sites it is likely that there will be a few sites where the point source 
gridding approximation gives results quite different for the exact results. The commands ``oq compare`` allows you to 
figure out which are the problematic sites, where they are and how big is the difference from the exact results.

You should take into account that even the “exact” results have uncertainties due to all kind of reasons, so even a 
large difference can be quite acceptable. In particular if the hazard is very low you can ignore any difference since 
it will have no impact on the risk.

Points with low hazard are expected to have large differences, this is why by default *oq compare* use an absolute 
tolerance of 0.001g, but you can raise that to 0.01g or more. You can also give a relative tolerance of 10% or more. 
Internally ``oq compare`` calls the function ``numpy.allclose`` see https://numpy.org/doc/stable/reference/generated/numpy.allclose.html 
for a description of how the tolerances work.

By increasing the ``pointsource_distance`` parameter and decreasing the ``ps_grid_spacing`` parameter one can make the 
approximation as precise as wanted, at the expense of a larger runtime.

NB: the speedup depends on the model and on the number of sites: with few sites it can be a lot smaller.

How to determine the right value for the ``ps_grid_spacing`` parameter
----------------------------------------------------------------------

The recommended way is to calibrate the point-source approximations with::

	$ oq engine --calibrate job.ini

The engine compares the hazard maps of the point sources on a sample of
sites with reference maps computed without gridding. It logs the chosen
values, stores them in the datastore and stops.

The calibration works as follows (in engine v3.27, it may change in the future):

- The engine uses at most 300 sites, one GMPE per source group, the two
  intensity measure types closest to 0.2 s and 1 s, and every other
  intensity level.
- It uses all the point sources if the model is small enough. Otherwise it
  samples at least half of the point sources in each group, with a fixed
  seed for reproducibility, and rescales the rates to compensate for the
  sources not in the sample.
- The reference uses a ``pointsource_distance`` of 100 km to limit the cost
  for models with large maximum distances.
- With automatic spacing, the engine tries 45, 30 and 15 km in that order.
  At each spacing it tests point-source distances of 25, 50 and 75 km.
  A spacing or distance specified in the job file stays fixed.
- The engine divides the absolute difference in each hazard map value by
  ``0.002 + 0.02 * |reference|``, with accelerations in g. It stops at the
  first spacing where the 99th percentile of this normalized error
  (``p99_norm``) is at most 1 for at least one distance.
- At that spacing the engine chooses the cheapest qualifying distance.
  A cheaper distance with ``1 < p99_norm <= 1.1`` also qualifies if the
  fraction of map values outside tolerance exceeds 1% by at most one
  estimated standard error. The estimate groups values by site because
  the periods and probabilities of exceedance at a site are correlated.
  Masked values near the maximum distance are excluded. The allowance
  decreases as the sample covers more sites and vanishes when all sites
  are used. The calibration table reports the original errors.
- If no spacing passes, the engine chooses the cheapest candidate whose
  ``p99_norm`` is within 10% of the minimum. The weight estimates the cost
  of calculating hazard for the sampled point sources.

An earlier calibration of the Canada model (CND, 482,898 sites) used
candidate spacings of 50, 25 and 15 km and a relative tolerance of 1%. The
whole preclassical phase, which includes the calibration, takes about one minute on 16 cores::

	 psgs   psd      weight   mean_err    p99_err  p99_norm
	   50    15     7573185     0.0012    0.0135    3.6039
	   50    25     8300487     0.0009    0.0096    2.5132
	   50    50    10561253     0.0005    0.0049    1.2019
	   50    75    13350315     0.0003    0.0032    0.9436
	Using ps_grid_spacing=50.0, pointsource_distance=75.0

The errors are absolute, in g, while p99_norm is the normalized error used to choose the candidate. The grid spacings
are tried from the largest to the smallest, and the search stops at the first one with a candidate within the
tolerance, so the 25 and 15 km grids are not tried here: the 50 km candidates with a pointsource_distance of 15, 25
and 50 km have p99_norm above 1, the one with 75 km has p99_norm of 0.94, and it is chosen.

Once the values are known, run the full calculation with them, for instance ``oq run job.ini -p ps_grid_spacing=50 pointsource_distance=75``. The precision can be checked with ``oq compare hcurves`` and ``oq compare uhs``, and the
performance with ``oq show performance``.

Since version 3.27 the number of contexts generated by the calculation is stored in the ``nctxs`` dataset of the datastore, with the
following fields, which are useful to understand how much the approximations reduce the work:

- ``exact``: the estimated number of contexts without the approximations on the point sources, i.e. without gridding,
  without ``magnitude_rounding`` and with a ``pointsource_distance`` of 1000 km;
- ``collapsed``: the number of contexts actually computed;
- ``separate``: the number of contexts without the variant sources optimization (see :ref:`variant-sources`), i.e. if
  the variants of the sources were computed separately; it is equal to ``collapsed`` when the optimization is not used.

The fields can be displayed with ``oq show context_reduction <calc_id>``, which also displays the reduction factors of the
approximations (``exact/collapsed``) and of the variant sources optimization (``separate/collapsed``).

For instance, if the engine logs a line like::

	cfactor = 372_315, estimated reduction factor 27.05

then 372,315 contexts have been computed, while without approximations they would have been around 27 times more.

If you want to explore other values, you can run a sensitivity analysis. The command ``oq sensitivity_analysis``
prints a bash script which creates one calculation for each combination of the parameters, given in TOML syntax::

	$ oq sensitivity_analysis job.ini 'ps_grid_spacing = [0, 25, 50]' > sa.sh
	$ bash sa.sh

The script runs the calculations one after the other, and at the end it collects them with ``oq collect_jobs``. The
calculation with ``ps_grid_spacing=0`` is the reference, but notice that it still uses the ``pointsource_distance``
approximation, with the default of 100 km, so it is not the exact calculation unless the ``pointsource_distance`` is set
to 1000 km as well. To speed up the sensitivity analysis on large models, set the environment variable
``OQ_SAMPLE_SITES=.01``, which uses 100 times less sites (``oq show performance`` shows the timings of the calculations).

Note that the calibration, the weights and the precision of the ``ps_grid_spacing`` approximation change at every
release, so only the results at a fixed release are meaningful and you should not expect the same numbers and
performance across releases even if the model and the parameters are the same.

The magnitude_rounding approximation
------------------------------------

The hazard is a smooth function of the magnitude, therefore a source with many closely spaced magnitudes can be
approximated with fewer magnitudes. This is an experimental feature, enabled by setting the width of the intervals::

	magnitude_rounding = 0.3

The magnitudes in each interval are replaced with the central one. The rates are corrected by the factor
``10 ** (0.6 * (mag - central_mag))``, otherwise the hazard would be overestimated. Unlike ``width_of_mfd_bin``, this
parameter does not change the range of the magnitudes and works for all kinds of MFDs. The contexts are reduced before
building them, so the cost of the approximation is negligible.

The approximation applies to the Poissonian point sources, including the ones coming from the area and multipoint sources,
and to the simple, complex and kite faults, but not to the sources modified by the logic tree. For the faults the width of
the intervals is at most 0.3, since the hazard near a fault is more sensitive to the magnitudes; moreover, two magnitudes
are not merged if the number of ruptures changes abruptly between them, i.e. when the big ruptures stop to fit in a part
of the fault. It is disabled if there are at most ``max_sites_disagg`` sites. The
coefficient 0.6 was determined for truncated Gutenberg-Richter MFDs: with a different kind of MFD you should check the
precision by comparing with a calculation without rounding.

The precision of the gridding
-----------------------------

The precision of the ``ps_grid_spacing`` approximation depends on the engine release, and it has improved
substantially in engine 3.27 compared with the past. As an example, consider the Lisbon site of the EUR model
(``ps_grid_spacing=50`` and ``pointsource_distance=50``) compared with the reference without gridding
(``ps_grid_spacing=0`` and ``pointsource_distance=1000``, i.e. the exact calculation). For the mean PGA hazard curve,
the maximum relative difference from the reference, for probabilities of at least 1e-4, is 7.7% with engine 3.26 and
0.7% with engine 3.27, so the error has been reduced by an order of magnitude. The reduction is smaller at long
periods: for SA(2.0) it goes from 2.7% to 1.5%. With engine 3.27 we have *much* better precision without losing
performance, so much that in the hazard curves or UHS plots it is impossible to see the difference visually. Of course
for very small intensities numeric errors are much larger because the rates are very sensitive to the maximum distance
and to many details, however below 0.01 g there is no reason to be precise since the hazard is too small to have a
practical effect.

Measuring the reduction of the contexts
---------------------------------------

The ``classical`` calculator logs, at the end of the classical phase, the number of contexts it computes (``cfactor``)
and the estimated reduction factor with respect to the exact calculation, i.e. with ``ps_grid_spacing=0``, no
``magnitude_rounding`` and a ``pointsource_distance`` of 1000 km. For instance, a line like::

	cfactor = 56_527_540, estimated reduction factor 17.52

means that the calculation computes about 17.5 times fewer contexts than the exact one. The factor takes into account all
the approximations on the point sources together: to know the effect of a single approximation you can repeat the
calculation without it. The rounding of the magnitudes of the faults is not counted, since it is performed in the
preclassical phase. The number of contexts of the exact calculation is estimated from the distances between the sites
and the sources, with an accuracy of a few percent.
The runtime is not directly proportional to the number of contexts, so it is useful to measure it as well: the
classical time is the one reported in the logs by the line ``Received ... from classical``.

The following table shows the results of the ``performance.zip`` calculation, which can be downloaded from
https://downloads.openquake.org/jobs/performance.zip. The calculations were run with an AMD Ryzen 9
9955HX 16-Core Processor:

.. list-table::
   :header-rows: 1

   * - pointsource_distance
     - ps_grid_spacing
     - classical time (s)
     - cfactor (contexts)
     - reduction factor
   * - 1000
     - 0
     - 1011
     - 1,006,014,489
     - 1.00
   * - 100
     - 0
     - 326
     - 300,941,271
     - 3.34 (estimated)
   * - 25
     - 25
     - 58
     - 56,527,540
     - 17.52 (estimated)

Note that the efficiency of the gridding and of the ``pointsource_distance`` approximation depends very
much on the version of the engine: the numbers above are valid for the engine version 3.27 and they will change in
other versions, as well as they will depend on the hardware. They are meant to show how to read the logs, not
as a benchmark.

.. _variant-sources:

Variant sources optimization
----------------------------

When the source model logic tree contains uncertainties on the sources, every source has several *variants*, one for
each combination of the branches applied to it. If the uncertainties only change the magnitude-frequency
distribution of the source, and not its geometry, the variants have the same ruptures with different occurrence
rates, so the contexts (and the distances) can be computed only once and shared by all the variants: the number
of contexts can be reduced by up to the number of variants, and the calculation can become much faster.

Since version 3.27 the engine applies this optimization automatically to the variants of a source satisfying the
following conditions:

- the sources are Poissonian, i.e. not mutually exclusive, not in a cluster and with a Poisson temporal occurrence
  model;
- the uncertainties are geometry-preserving, i.e. ``abGRAbsolute``, ``abMaxMagAbsolute``, ``bGRAbsolute``,
  ``bGRRelative``, ``bACAbsolute``, ``bACRelative``, ``maxMagGRAbsolute``, ``minMagGRAbsolute``, ``maxMagGRRelative``,
  ``maxMagGRRelativeNoMoBalance``, ``maxMagAndDeltaMagACRelative``, ``maxMagAndDeltaMagACRelativeNoMoBalance``,
  ``incrementalMFDAbsolute``, ``multiMFDAbsolute``, ``truncatedGRFromSlipAbsolute``, ``recurSet``, ``recurRow`` or ``rateSplit``; the
  geometry-changing uncertainties (for instance ``setLowerSeismDepthAbsolute``) split the variants in groups with
  the same geometry, and the optimization is applied within each group;
- the magnitudes of each variant are contained in the magnitudes of the variant with the most magnitudes (the
  *base*), as it happens for instance for the ``maxMagGRAbsolute`` variants of a truncated Gutenberg-Richter
  distribution; the variants with other magnitudes are grouped separately.

The contexts are computed for the base variant and the probabilities of exceedance are computed once for each
magnitude. Since the rates are linear in the occurrence rates of Poissonian ruptures, the contributions
``occurrence_rate * poe`` of the ruptures of each source are summed once, and every variant gets the sum multiplied
by the ratio between its occurrence rate and the occurrence rate of the base at that magnitude (zero for the
magnitudes missing in the variant, for instance the ones above its maximum magnitude). Unlike the approximations
in this page, the optimization does not change the results, apart from floating-point rounding.

At the end of the classical phase the engine logs the reduction of the contexts due to the optimization, i.e. the
ratio between the contexts that the variants would generate if computed separately and the contexts actually
computed, which are stored in the ``separate`` and ``collapsed`` fields of the ``nctxs`` dataset; they can be
displayed with ``oq show context_reduction <calc_id>``.

Notice that the optimization applies only to the variants generated by the logic tree: if the same source appears
in several source model files with different magnitude-frequency distributions, each copy is computed separately
and the engine logs a warning suggesting to keep a single copy and to move the distributions in the logic tree,
for instance with an ``incrementalMFDAbsolute`` uncertainty.

As an example, consider the ``LogicTreeCase2ClassicalPSHA`` demo (see :ref:`Case2 demo <logic-tree-case2>`), where
the sources ``first`` and ``second`` have 9 variants each, given by 3 ``abGRAbsolute`` and 3 ``maxMagGRAbsolute``
branches. The following comparison runs the demo with ``OQ_DISTRIBUTE=no`` on the same machine with engine 3.26.2,
where every variant is computed separately, and with the master branch (version 3.27), where the uncertainties are
applied in the workers (see :ref:`classical-internals`) and the optimization is used. The timings are from a single
run of each version::

	                                        engine 3.26.2    master
	ClassicalCalculator.run (s)                     5.69      0.90
	number of contexts                            22,422     2,935
	number of ruptures                            35,916     4,461
	calls to get_distances (classical phase)      14,496     1,620
	total wall-clock time (s)                      39.3       3.3

The difference is visible in the ``source_info`` dataset: engine 3.26.2 stores 18 entries, i.e. 9 copies of each
source with a semicolon suffix (``first;0``, ..., ``first;8``), one for each combination of the ``abGRAbsolute``
and ``maxMagGRAbsolute`` branches applied to the source, while master stores 2 entries, one for each source, since
the uncertainties are applied in the workers.

The hazard curves and the hazard maps of the two runs are the same within the tolerance of ``oq compare``
(``atol=0.001``, ``rtol=0%``). The classical phase is 6.3 times faster and the number of contexts is reduced by a
factor of 7.6 (the contexts were counted directly in both engines, and the counts match the logged ``cfactor``);
in master the reduction is logged as::

	The variant sources optimization reduced the contexts from 22_422 to 2_935, a factor 7.64

The comparison was performed before the final version of engine 3.27, where the ``pointsource_distance`` is the same for
all the magnitudes of a source. That increases a bit the number of contexts of the area source, so now you will see::

	The variant sources optimization reduced the contexts from 34_722 to 4_321, a factor 8.04

The same numbers are displayed by ``oq show context_reduction``.

The reduction factor of 7.64 is explained as follows:

- engine 3.26.2 computes the contexts of all the 9 copies of each source;
- master computes the 9 variants of a source together (see ``make_results``): both ``abGRAbsolute`` and
  ``maxMagGRAbsolute`` keep the geometry, so the contexts are computed only once, for the variant with the most
  magnitudes, and the occurrence rates are rescaled for each variant, with a zero rate for the magnitudes above the
  maximum magnitude of the variant.

The reduction is less than 9 because of ``maxMagGRAbsolute``: in engine 3.26.2 the copies with a smaller maximum
magnitude have fewer contexts, since the ruptures above their maximum magnitude are cut out, while master computes
the contexts of the largest maximum magnitude. For the area source ``first`` (maximum magnitude 7.0, 7.3 or 7.6)
the copies have 1,672, 2,064 and 2,530 contexts, each repeated 3 times, i.e. 18,798 contexts against 2,530 in
master, a factor of 7.4. For the fault source ``second`` (maximum magnitude 7.5, 7.8 or 8.0) the ruptures above
magnitude 7.5 cover the whole fault, so there are few of them and the cut is small: 3,624 contexts against 405, a
factor of 8.9.

The distances are computed only for the fault source ``second``, since the point sources use a faster path. The demo
has a single site and ``get_distances`` is called 4 times per rupture, so the calls in the classical phase are
reduced by the same factor of 8.9 as the contexts of ``second``. Engine 3.26.2 makes 1,716 more calls in the
preclassical phase, to estimate the weight of the sources.
