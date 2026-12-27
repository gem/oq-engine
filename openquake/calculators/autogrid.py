# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2026 GEM Foundation
#
# OpenQuake is free software: you can redistribute it and/or modify it
# under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# OpenQuake is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with OpenQuake. If not, see <http://www.gnu.org/licenses/>.
"""
Calibration of ps_grid_spacing and pointsource_distance, performed in
preclassical when the user sets ``ps_grid_spacing = auto``, or only of the
pointsource_distance when the user sets a ps_grid_spacing without a
pointsource_distance.

The rates of the point sources are computed on a sample of sites evenly
spread over the region (with a single GMPE per group, two IMTs and the
maximum distance of the calculation), both for a reference setting (no
gridding and pointsource_distance = 100 km) and for a set of candidate
pairs (ps_grid_spacing, pointsource_distance); the cheapest candidate with
a 99th percentile of the error on the hazard maps, normalized by
ATOL + RTOL * |reference| (as in numpy.testing.assert_allclose), below 1
is chosen or, if there is none, the cheapest candidate with an error close
to the smallest one. At the selected spacing, a cheaper distance just
outside the tolerance can be chosen within the sampling uncertainty.
The hazard map values depending on ruptures within a grid diagonal
from the maximum distance are ignored,
since there the error depends on the arbitrary cutoff.

With ``ps_grid_spacing = auto`` the candidates are tried also with
ps_grid_levels = 2, unless the user sets ps_grid_levels or
pointsource_distance. The levels reduce
the contexts, but splitting the cells has a cost which is relevant when
there are few sites per cell (see _split_cost).
"""
import copy
import logging
from collections import namedtuple
import numpy
import pandas
from openquake.baselib import parallel
from openquake.baselib.general import (
    AccumDict, WeightedSequence, block_splitter, random_filter)
from openquake.hazardlib.hazard_maps import compute_hmaps
from openquake.hazardlib.calc.mean_rates import to_probs
from openquake.hazardlib.source.point import grid_point_sources
from openquake.hazardlib.calc.filters import split_source
from openquake.hazardlib.source_weight import PAIR_COST, num_eff_gsims
from openquake.hazardlib.geo.mesh import Mesh
from openquake.hazardlib.site import SiteCollection

Candidate = namedtuple(
    'Candidate',
    'ps_grid_spacing pointsource_distance ps_grid_levels weight '
    'mean_err p99_err p99_norm')

GRID_SPACINGS = [15., 30., 45.]  # candidate values in km
PS_DISTANCES = [0., 25., 50., 75.]  # candidate values in km
# candidate pairs (pointsource_distance, ps_grid_levels) if both are to be
# calibrated. NB: a large distance is expensive with a single grid, while it
# costs ~3 times less with the levels, so 75 km is tried only with the levels:
# in this way the calibration is not slower than with PS_DISTANCES only
DISTANCES_LEVELS = [(0., 0), (25., 0), (50., 0), (50., 2), (75., 2)]
# reference (ps_grid_spacing, pointsource_distance, ps_grid_levels): no
# gridding and pointsource_distance = 100 km; using 1000 km would be exact
# but too expensive with large maximum distances (e.g. in AUS)
REFERENCE = (0., 100., 0)
# the errors on the hazard maps are close when |h - r| <= ATOL + RTOL * |r|,
# as in numpy.testing.assert_allclose(h, r, rtol=RTOL, atol=ATOL)
ATOL = .002  # absolute tolerance on the hazard maps (in g)
RTOL = .02  # relative tolerance on the hazard maps
# the calibration uses only the IMTs with the periods closest to these:
# the largest errors are at 0.2 s in SAM and at 1.0 s in Tonga
PERIODS = [.2, 1.]
LEVEL_STEP = 2  # use one hazard level every LEVEL_STEP in the calibration
# cost of building the contexts for a cell obtained by splitting a gridded
# source (~2 ms), in units of the cost of a context for a single GMPE and a
# single IMT (~.26 us); it was measured in ALS
SPLIT_COST = 8000
MAX_PAIRS = 10_000_000  # target pairs per calibration source batch
# minimum weight of a calibration subtask (see _grid_and_weight), a fraction
# of a second (in AUS a subtask processes about 4E5 weight units per second);
# without it a small calibration would be split in thousands of tiny
# subtasks, since the number of blocks depends on concurrent_tasks
MIN_WEIGHT = 100_000
# all the point sources are used if the weight of the reference is below
# FULL_WEIGHT, otherwise a random sample with at least MIN_FRACTION of them;
# NB: it must not depend on the number of cores, or else different machines
# would choose different parameters
FULL_WEIGHT = 5_000_000
MIN_FRACTION = 1 / 2
NSITES = 300  # size of the sample of sites
# When no candidate is within the tolerance, the candidates with an error
# up to 10% larger than the smallest one are considered equivalent
# Also cap the allowance for sampling uncertainty at 10% of the tolerance.
CLOSE = .1
# The pairs (pointsource_distance, ps_grid_levels) with an error more than
# HOPELESS times the tolerance are not tried again with a smaller spacing
HOPELESS = 2.
# the points of a cell are within a diagonal from the location of the
# collapsed point source, which is inside the cell
DIAGONAL = numpy.sqrt(2) * max(GRID_SPACINGS)
# the errors on the hazard map values changing by more than boundary_factor
# times the tolerance without the ruptures within a DIAGONAL from the
# maximum distance are ignored (see _boundary_mask); with a factor of 1
# the far ruptures of the ordinary sources would mask 8% of the values in
# EUR and 23% in classical/case_43, with 5 only 0.5% in EUR (the sites
# near the cutoff of the Vrancea deep sources) and none in case_43


def calibration(srcs, sites, cmaker, keys, factor, monitor):
    """
    :param keys: triples (ps_grid_spacing, pointsource_distance,
                 ps_grid_levels) with the same spacing and levels, sorted
                 by distance
    :param factor: number of point sources in the group divided by the number
                   of sampled ones; it multiplies the rates and the weight
    :returns: a dictionary key -> AccumDict(rates, weight), with
              rates of shape (N, L), for Starmap.reduce; the reference
              has also the rates near the maximum distance (band)

    The weight is computed as in source_weight.estimate_weight, from the
    number of contexts and (rupture, site) pairs; unlike the time on the
    sample, it ranks correctly the cost of the full calculation
    """
    # NB: the child monitors are attached to an unregistered copy of the
    # monitor, so that the calibration does not show up in the performance
    # report (in particular 'building contexts' in the preclassical phase)
    cmaker.init_monitoring(monitor.new())
    out = AccumDict()
    # Keep the batched magnitudes and shared distances, but release the
    # contexts between source batches instead of retaining the whole task.
    for block in block_splitter(
            srcs, MAX_PAIRS, lambda src: src.num_ruptures * len(sites)):
        out += _calibrate_batch(block, sites, cmaker, keys)
    if factor != 1:
        # NB: without this correction the hazard would be underestimated and
        # so would be the errors, since the tolerance is mostly absolute
        for key, dic in out.items():
            out[key] = AccumDict({k: v * factor for k, v in dic.items()})
    return out


# rates of shape (N, L) of the given contexts, with a single gsim
def _get_rates(cmaker, ctx, nsites):
    rates = numpy.zeros((nsites, cmaker.imtls.size))
    if len(ctx):
        rmap = cmaker.get_rmap(ctx)
        rates[rmap.sids] = rmap.array[:, :, 0]
    return rates


# cost of splitting the cells with ps_grid_levels, in units of the sample.
# With more sites than in the sample the split cells are more, but they
# cannot be more than all the cells, while the contexts are proportional
# to the sites: the splitting is negligible if there are many sites per cell
def _split_cost(srcs, cmaker, levels, nsplit):
    ncells = sum(min(4 ** level, len(src.pdata['array']))
                 for src in srcs if src.code == b'p'
                 for level in range(1, levels + 1))
    return cmaker.split_cost * min(nsplit, ncells * cmaker.site_fraction)


# Build the contexts of one batch with ps_grid_levels > 0
def _calibrate_levels(srcs, sites, cmaker, keys):
    out = {}
    for key in keys:
        _psgs, psd, levels = key
        cm = copy.copy(cmaker)
        cm.pointsource_distance = psd
        cm.ps_grid_levels = levels
        # .ir_mon is entered once per source and once per generated piece
        # (see contexts.point.genctxs_Pp)
        before = cm.ir_mon.counts
        ctx = cm.from_srcs(srcs, sites)  # sets src.nsites
        nsplit = max(cm.ir_mon.counts - before - 2 * len(srcs), 0)
        pairs = sum(src.num_ruptures * src.nsites for src in srcs)
        out[key] = AccumDict(dict(
            rates=_get_rates(cm, ctx, len(sites)),
            weight=len(ctx) + pairs / PAIR_COST +
            _split_cost(srcs, cm, levels, nsplit)))
    return out


# Build and consume the contexts of one bounded batch of point sources;
# for the reference, also the rates of the ruptures within a DIAGONAL from
# the maximum distance are returned (as `band`), see _boundary_mask
def _calibrate_batch(srcs, sites, cmaker, keys):
    if keys[0][2]:  # with levels
        return _calibrate_levels(srcs, sites, cmaker, keys)
    psds = [psd for _psgs, psd, _levels in keys]
    # the contexts for the different distances are built at once, sharing
    # the ruptures, which is much faster
    ctxs = cmaker.from_srcs(srcs, sites, psds)  # sets src.nsites
    pairs = sum(src.num_ruptures * src.nsites for src in srcs)
    out = {}
    for key, psd in zip(keys, psds):
        ctx = ctxs[psd]
        out[key] = AccumDict(dict(rates=_get_rates(cmaker, ctx, len(sites)),
                                  weight=len(ctx) + pairs / PAIR_COST))
        if key == REFERENCE:
            # NB: ctx is an empty list if no rupture is close to the sites
            if len(ctx):
                mdist = cmaker.maximum_distance(ctx.mag)
                ctx = ctx[ctx.rrup > mdist - DIAGONAL]
            out[key]['band'] = _get_rates(cmaker, ctx, len(sites))
    return out


def to_be_gridded(src):
    """
    :param src: a source object
    :returns: True for the sources gridded by the engine, i.e. the point
        sources and the area and multipoint sources, except the ones
        modified by the uncertainties (bysrc_unc), which are split in the
        workers and never gridded (see preclassical.preclassical and
        classical.groups_gkeys), so they are ignored by the calibration
    """
    return src.code == b'P' or (src.code in b'AM' and not src.bysrc_unc)


# the points farther than the maximum distance plus the margin from all
# the sample sites are ignored; the engine keeps a (collapsed) point
# source if its location is within the maximum distance plus its
# max_radius from a site, so the margin keeps complete the grid cells
# crossing the maximum distance; NB: the points of an area source have
# all the same max_radius, so only the first point is considered
def _get_margin(sg, maxdist):
    radius = 0.
    for src in sg:
        if src.code in b'AM':
            points = [next(iter(src))] if src.code == b'A' else src
        elif src.code == b'P':
            points = [src]
        else:
            continue
        for point in points:
            radius = max(radius, point.max_radius(maxdist))
    return DIAGONAL + radius


# split the area and multipoint sources in point sources, keeping only
# the points close to the sample sites (a source without close points is
# not split at all, which is important since splitting is slow); the
# point sources of the composite source model are not modified; a source
# with a single point is not split by split_source, so it is not gridded
# by the engine and it is ignored, since it gives no gridding error
def prepare_points(sg, sites, maxdist):
    """
    Return the calibration points of a source group, i.e. its point
    sources (including the ones obtained by splitting the area and
    multipoint sources) within the maximum distance plus a margin (see
    _get_margin) from at least one site of the sample.

    :param sg: a source group
    :param sites: the sample of sites used in the calibration
    :param maxdist: the maximum distance of the group, in km
    :returns: a list of point sources
    """
    dist = maxdist + _get_margin(sg, maxdist)
    points = []
    for src in sg:
        if src.code in b'AM':
            mesh = (src.mesh if src.code == b'M' else
                    src.polygon.discretize(src.area_discretization))
            if sites.count_close(Mesh(mesh.lons, mesh.lats), dist).any():
                points.extend(s for s in split_source(src) if s.code == b'P')
        elif src.code == b'P':
            points.append(src)
    if points:
        mesh = Mesh.from_coords(
            [(p.location.x, p.location.y) for p in points], sort=False)
        close = sites.count_close(mesh, dist)
        points = [p for p, c in zip(points, close) if c]
    return points


# grid the point sources of a group with the given spacing (0 means no
# gridding) and weight the gridded sources, to balance the calibration
# subtasks, with weight = number of ruptures * (number of sites within
# the maximum distance from the location of the source + 1)
def _grid_and_weight(points, sites, maxdist, psgs, levels=0):
    srcs = grid_point_sources(points, psgs, by_depth=levels > 0)
    mesh = Mesh.from_coords(
        [(src.location.x, src.location.y) for src in srcs], sort=False)
    nsites = sites.count_close(mesh, maxdist)
    return [(src, src.num_ruptures * (n + 1)) for src, n in zip(srcs, nsites)]


# use all the points if the weight of the reference is below the limit,
# otherwise a random sample of them, never smaller than MIN_FRACTION
def _sample_points(points, sites, maxdist, limit):
    """
    :returns: the sampled points and the factor (number of points) /
              (number of sampled points)
    """
    weight = sum(w for _, w in _grid_and_weight(points, sites, maxdist, 0.))
    fraction = max(limit / weight, MIN_FRACTION)
    if fraction >= 1:
        return points, 1.
    # an empty sample is replaced by the first source
    sample = random_filter(points, fraction) or points[:1]
    return sample, len(points) / len(sample)


def calibrate_group(sg, sites, cmaker, keys, limit, monitor):
    """
    Prepare the calibration points of a source group, sample them and
    grid them with each spacing in the keys, yielding a calibration
    subtask for each block of gridded sources.

    :param sg: a source group
    :param sites: the sample of sites used in the calibration
    :param cmaker: the calibration ContextMaker of the group
    :param keys: triples (ps_grid_spacing, pointsource_distance,
                 ps_grid_levels)
    :param limit: maximum weight of the group to use all of its points
    :param monitor: a Monitor instance
    """
    maxdist = cmaker.maximum_distance.y[-1]
    points = prepare_points(sg, sites, maxdist)
    if not points:
        return
    points, factor = _sample_points(points, sites, maxdist, limit)
    # each spacing is split in up to concurrent_tasks / 2 blocks with
    # weight at least MIN_WEIGHT, so that the subtasks are small also
    # when a few groups contain most of the points
    nblocks = max(cmaker.oq.concurrent_tasks // 2, 1)
    for psgs, levels in sorted({(psgs, lev) for psgs, _psd, lev in keys}):
        # the distances for the same spacing are computed in the same
        # subtask, sharing the contexts, so that trying all the distances
        # costs little more than one (but not with ps_grid_levels)
        ks = sorted(key for key in keys if (key[0], key[2]) == (psgs, levels))
        pairs = _grid_and_weight(points, sites, maxdist, psgs, levels)
        maxweight = max(sum(w for _, w in pairs) / nblocks, MIN_WEIGHT)
        for blk in block_splitter(pairs, maxweight, lambda p: p[1]):
            yield (calibration, WeightedSequence(blk), sites, cmaker, ks,
                   factor)


# the IMTs with the periods closest to PERIODS, or all the IMTs if there
# are less than 3 IMTs with a period (PGA included)
def _calib_imts(oq):
    imts = oq.imt_periods()
    if len(imts) < 3:
        return list(oq.imtls)
    periods = numpy.array([imt.period for imt in imts])
    chosen = {imts[numpy.abs(periods - period).argmin()].string
              for period in PERIODS}
    return [imt for imt in oq.imtls if imt in chosen]


# ContextMaker with a single GMPE, the given IMTs and one level every
# LEVEL_STEP: the error of the gridding is geometric and does not depend
# much on the GMPE, while the cost of the calibration is proportional to
# the number of GMPEs, IMTs and levels. The GMPE is the one with the
# largest weight (the first one if the weights are missing): the errors
# are absolute, so they are underestimated by a GMPE with low ground
# motions, like the first branch of the ESHM20 backbones in EUR (weight
# .002). NB: the maximum distance must be the one of the calculation:
# the gridding moves the points near the maximum distance across it, and
# in EUR the Vrancea deep sources, at the 500 km of 'Non-Subduction Deep',
# halve the hazard of sites in Ukraine with ps_grid_spacing=45; with the
# maximum distance cut to 300 km the calibration could not see that
def _calib_cmaker(cmaker, imts, site_fraction):
    gsims = list(cmaker.gsims)
    wei = getattr(cmaker, 'wei', None)
    idx = 0 if wei is None or len(wei) != len(gsims) else numpy.argmax(wei)
    # the calibration ContextMaker is sent to thousands of subtasks, so it
    # is kept small: the realizations of the gsim are replaced by a dummy
    # one (only the rates of the gsim are used, see _get_rates), .conv is
    # rebuilt by restrict for that gsim only and the monitor is replaced
    # by a copy without the children of the other ContextMakers
    new = cmaker.copy(gsims={gsims[idx]: numpy.zeros(1, numpy.uint32)},
                      batch_point_sources=True, monitor=cmaker.monitor.new())
    new = new.restrict(imts, LEVEL_STEP)
    # used in _split_cost; the cost of splitting does not depend on the GMPEs
    # and IMTs of the calculation, so it is relevant when they are few
    new.split_cost = SPLIT_COST / num_eff_gsims(gsims) / len(cmaker.imtls)
    new.site_fraction = site_fraction
    return new


def calibrate(csm, cmakers, sitecol, oq, h5=None):
    """
    Determine ps_grid_spacing, pointsource_distance and ps_grid_levels by
    comparing the hazard maps of the point sources on a sample of sites with
    the reference ones. The grid spacings are tried from the largest to the
    smallest, each one with all the distances, stopping at the first
    spacing with a candidate within the tolerance. The cheapest distance
    is chosen allowing for site sampling uncertainty (see _pick_distance).

    If ps_grid_spacing is a fixed value, only the pointsource_distance
    is calibrated, keeping that spacing and the levels of the user.

    :returns: (ps_grid_spacing, pointsource_distance, ps_grid_levels) or
              None if there are no point sources
    """
    # NB: with a fixed spacing the candidates are only the distances
    spacings = GRID_SPACINGS if oq.auto_grid else [oq.ps_grid_spacing]
    # only the sources to be gridded are sent to the calibration tasks,
    # since the other sources (for instance the faults) can be large
    sgs = {}
    for sg in csm.src_groups:
        srcs = [src for src in sg if to_be_gridded(src)]
        if srcs and not sg.atomic:
            sgs[sg.sources[0].grp_id] = grp = copy.copy(sg)
            grp.sources = srcs
    if not sgs:
        return None
    distances = ([oq.pointsource_distance['default']] if oq.psd_given
                 else PS_DISTANCES)
    if oq.auto_grid and not oq.levels_given and not oq.psd_given:
        pairs = DISTANCES_LEVELS
    else:  # keep the levels of the user (0 by default)
        pairs = [(psd, oq.ps_grid_levels) for psd in distances]
    imts = _calib_imts(oq)
    # a complete SiteCollection, so that the tasks receive only the sample
    sites = SiteCollection.from_(sitecol.reduce(NSITES).array)
    sites.make_complete()
    site_fraction = len(sites) / len(sitecol)
    cmakers = {grp_id: _calib_cmaker(cmakers[grp_id], imts, site_fraction)
               for grp_id in sgs}
    return select_candidate(sgs, cmakers, sites, oq, spacings, pairs, h5,
                            site_fraction)


def run_calibration(keys, sgs, sites, cmakers, h5):
    """
    Run the calibration for the given keys (ps_grid_spacing,
    pointsource_distance, ps_grid_levels), with a task per source group
    generating the calibration subtasks (see calibrate_group).

    :returns: a dictionary key -> AccumDict(rates, weight)
    """
    limit = FULL_WEIGHT / len(sgs)  # the total weight is bounded
    args = [(sg, sites, cmakers[grp_id], keys, limit)
            for grp_id, sg in sgs.items()]
    if len(args) == 1:
        # NB: a Starmap knowing that there is a single task would run it, and
        # all of its subtasks, in the current process, i.e. on a single core
        args = iter(args)
    return parallel.Starmap(calibrate_group, args, h5=h5).reduce()


def select_candidate(sgs, cmakers, sites, oq, spacings, pairs, h5,
                     site_fraction=1.):
    """
    Compare the candidates on the prepared sample of sites and return the
    best parameters; the candidates are stored in the datastore as
    `calibration`, if h5 is given.

    :param pairs: the candidates (pointsource_distance, ps_grid_levels)
    :param site_fraction: fraction of calculation sites in the sample
    :returns: a triple (ps_grid_spacing, pointsource_distance,
              ps_grid_levels) or None if there are no point sources close
              to the sample of sites
    """
    imtls = next(iter(cmakers.values())).imtls
    logging.info('Calibrating ps_grid_spacing among %s and '
                 '(pointsource_distance, ps_grid_levels) among %s on %d sites '
                 'with one GMPE per group', spacings, pairs, len(sites))
    # NB: the reference has no gridding also with a fixed spacing, since
    # the errors due to the gridding and to the pointsource_distance can
    # compensate (in SAM the error with respect to a gridded reference is
    # larger than the total error); the spacings are tried from the largest
    # (the cheapest) to the smallest, stopping at the first spacing with a
    # candidate within the tolerance; the levels are tried for each spacing
    rows = []
    for i, psgs in enumerate(sorted(spacings, reverse=True)):
        # the reference is computed in the first round
        keys = [(psgs, *pair) for pair in pairs] + [REFERENCE] * (i == 0)
        results = run_calibration(keys, sgs, sites, cmakers, h5)
        if i == 0:
            if REFERENCE not in results:  # no subtasks were generated
                return None
            refres = results.pop(REFERENCE)
            ref = get_hmaps(refres['rates'], imtls, oq)
            keep = _boundary_mask(refres, ref, imtls, oq)
        strict, marginal = [], []
        for row, near in _get_rows(results, ref, imtls, oq, keep,
                                   site_fraction):
            rows.append(row)
            if row.p99_norm <= 1.:
                strict.append(row)
            elif near:
                marginal.append(row)
        if strict:
            break
        # NB: the error decreases slowly with the spacing (in ALS from 4.1 to
        # 3.2 for psd=0 and from 2.4 to 1.9 for psd=25 going from 45 to 30 km)
        failed = {row[1:3] for row in rows
                  if row.ps_grid_spacing == psgs and row.p99_norm > HOPELESS}
        pairs = [pair for pair in pairs if pair not in failed] or pairs
    _log_rows(rows, len(sites))
    if h5:  # store the candidates, see `oq show calibration`
        h5.create_df('calibration', pandas.DataFrame(rows), nsites=len(sites))
    if strict:
        # Prefer a strict candidate when weights are equal.
        best = min(strict + marginal, key=lambda row: row.weight)
        if best.p99_norm > 1.:
            logging.info('Choosing pointsource_distance=%s '
                         '(p99_norm=%.4f)', best.pointsource_distance,
                         best.p99_norm)
    else:
        # No spacing passed. Compare all candidates close to the best.
        limit = min(row.p99_norm for row in rows) * (1 + CLOSE)
        best = min((row for row in rows if row.p99_norm <= limit),
                   key=lambda row: row.weight)
        logging.warning(
            'ps_grid_spacing=%s, pointsource_distance=%s, ps_grid_levels=%s: '
            'p99_err = %.4f g > ATOL + RTOL * |reference| (p99_norm=%.2f)',
            best.ps_grid_spacing, best.pointsource_distance,
            best.ps_grid_levels,
            best.p99_err, best.p99_norm)
    return best[:3]


# Estimate the standard error of the fraction outside the tolerance.
# This is approximate for the evenly spaced sample in geohash order.
# Each site is one observation since its IMTs and PoEs are correlated.
# Weight by the number of unmasked values at each site.
def _exceedance_stats(norm, site_fraction):
    sizes = (~numpy.isnan(norm)).sum(axis=(1, 2))
    counts = (norm > 1.).sum(axis=(1, 2))
    n = numpy.count_nonzero(sizes)
    if n < 2:
        return numpy.nan, numpy.nan  # cannot estimate sampling uncertainty
    frac = counts.sum() / sizes.sum()
    residuals = counts - frac * sizes
    # Finite population correction for sampling sites without replacement
    variance = (1. - site_fraction) * n / (n - 1) * (residuals @ residuals)
    se = numpy.sqrt(variance) / sizes.sum()
    return frac, se


# log the candidates, with the errors in g (the normalized p99 is the
# one used to choose the candidate)
def _log_rows(rows, nsites):
    lines = ['%5.0f %5.0f %6d %11.0f %10.4f %9.4f %9.4f' % (
        row.ps_grid_spacing, row.pointsource_distance,
        row.ps_grid_levels, row.weight,
        row.mean_err, row.p99_err, row.p99_norm)
        for row in rows]
    logging.info('Calibration on %d sites (errors on the hazard maps, in g)'
                 '\n psgs   psd levels      weight   mean_err    p99_err  '
                 'p99_norm\n%s', nsites, '\n'.join(lines))


def get_hmaps(rates, imtls, oq):
    """
    :param rates: rates accumulated over the investigation time by
                  ContextMaker.get_rmap, of shape (N, L)
    :param imtls: a DictArray with M IMTs
    :returns: the hazard maps, an array of shape (N, M, P)
    """
    curves = to_probs(rates).reshape(len(rates), len(imtls), -1)
    return compute_hmaps(curves, imtls, oq.poes or [.002105])


# the values of the reference hazard maps changing by more than
# boundary_factor times the tolerance when the ruptures within a DIAGONAL
# from the maximum distance are removed are masked (False); there the
# gridding moves the points across the maximum distance, so the error
# depends on the arbitrary cutoff and it is ignored: in EUR the Vrancea
# deep sources, at the 500 km of 'Non-Subduction Deep', halve the hazard
# of some sites in Ukraine
def _boundary_mask(result, ref, imtls, oq, boundary_factor=5):
    inner = numpy.maximum(result['rates'] - result['band'], 0.)
    hmaps = get_hmaps(inner, imtls, oq)
    tol = boundary_factor * (ATOL + RTOL * numpy.abs(ref))
    keep = numpy.abs(hmaps - ref) <= tol
    if not keep.all():
        logging.info('Ignoring the errors on %d hazard map values out of %d '
                     'depending on the maximum distance',
                     keep.size - keep.sum(), keep.size)
    return keep


# Absolute and normalized errors for the uniform hazard spectrum.
def _map_errors(hmaps, ref, imts, keep):
    uhs = [m for m, imt in enumerate(imts) if imt.startswith(('PGA', 'SA'))]
    errs = numpy.abs(hmaps[:, uhs] - ref[:, uhs])  # shape (N, U, P)
    if keep is not None:
        errs = numpy.where(keep[:, uhs], errs, numpy.nan)
    return errs, errs / (ATOL + RTOL * numpy.abs(ref[:, uhs]))


def uhs_errors(hmaps, ref, imts, keep=None):
    """
    :param hmaps: hazard maps in g, with the IMTs along the second axis
    :param ref: reference hazard maps with the same shape
    :param imts: the IMTs; only the uniform hazard spectrum ones (PGA and
        SA) are considered
    :param keep: if given, a boolean array with the same shape of the
        hazard maps; the values with keep=False are ignored
    :returns: arrays with one element per poe, the mean and the 99th
        percentile of the absolute errors on the UHS (in g), and the 99th
        percentile over all poes of the errors divided by
        ATOL + RTOL * |ref|, so that a value is close when it is <= 1
        (as in numpy.testing.assert_allclose)
    """
    return _error_stats(*_map_errors(hmaps, ref, imts, keep))


# Summarize the absolute errors per PoE and the normalized errors overall.
def _error_stats(errs, norm):
    return (numpy.nanmean(errs, axis=(0, 1)),
            numpy.nanpercentile(errs, 99, axis=(0, 1)),
            numpy.nanpercentile(norm, 99))


# Yield each candidate and whether sampling uncertainty allows a near miss.
# The mean and p99 absolute errors are the maxima over the PoEs.
def _get_rows(results, ref, imtls, oq, keep, site_fraction):
    imts = list(imtls)
    # sorted, so that the choice among equal weights does not depend on
    # the order in which the tasks finish
    for key, result in sorted(results.items()):
        hmaps = get_hmaps(result['rates'], imtls, oq)
        errs, norm = _map_errors(hmaps, ref, imts, keep)
        mean_err, p99_err, p99_norm = _error_stats(errs, norm)
        near = False
        if site_fraction < 1. and 1. < p99_norm <= 1. + CLOSE:
            frac, se = _exceedance_stats(norm, site_fraction)
            near = frac <= .01 + se
        yield Candidate(*key, result['weight'], mean_err.max(),
                        p99_err.max(), p99_norm), near
