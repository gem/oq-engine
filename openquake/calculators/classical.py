# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2014-2026 GEM Foundation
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

import io
import os
import copy
import time
import psutil
import logging
import operator
import numpy
import pandas
from PIL import Image
from openquake.baselib import parallel, hdf5, config, general
from openquake.baselib.general import (
    AccumDict, DictArray, groupby, humansize, delta)
from openquake.hazardlib import valid, InvalidFile
from openquake.hazardlib.site import TileGetter
from openquake.hazardlib.source_group import (
    read_csm, read_src_group, get_allargs)
from openquake.hazardlib.source_reader import (
    prepare_bset_values, modified_groups)
from openquake.hazardlib.cmakers import (
    build_cmakers, read_full_lt_by_label, read_unc_ts_sets)
from openquake.hazardlib.lt import (
    get_bset_value, GEOMETRY_PRESERVING)
from openquake.hazardlib.rmap_maker import (
    make_results, mag_support, VARIANT_DT)
from openquake.hazardlib.calc.filters import FilteredAway
from openquake.hazardlib.calc import hazard_curve
from openquake.hazardlib.calc import disagg
from openquake.hazardlib.calc.mean_rates import to_probs
from openquake.hazardlib.hazard_maps import check_hmaps
from openquake.hazardlib.map_array import (
    RateMap, MapArray, rates_dt, to_rates, make_hmaps)
from openquake.calculators import base, getters, preclassical, views

get_weight = operator.attrgetter('weight')
U16 = numpy.uint16
U32 = numpy.uint32
F32 = numpy.float32
F64 = numpy.float64
I64 = numpy.int64
TWO24 = 2 ** 24
TWO30 = 2 ** 30
TWO32 = 2 ** 32
GZIP = 'gzip'
BUFFER = 1.5  # enlarge the pointsource_distance sphere to fix the weight;
# with BUFFER = 1 we would have lots of apparently light sources
# collected together in an extra-slow task, as it happens in SHARE
# with ps_grid_spacing=50


def _store(rates, num_chunks, h5, mon=None, counts=None, gzip=GZIP):
    # NB: this is faster if num_chunks is not too large;
    # if the counts per chunk are given, the rates are already sorted by chunk
    logging.debug(f'Storing {humansize(rates.nbytes)}')
    newh5 = h5 is None
    if newh5:
        calc_dir = parallel.calc_dir(mon.filename)
        h5 = hdf5.File(f'{calc_dir}/{mon.task_no}.hdf5', 'a')
    try:
        h5.create_df(
            '_rates', [(n, rates_dt[n]) for n in rates_dt.names], gzip)
        hdf5.create(h5, '_rates/slice_by_idx', getters.slice_dt)
    except ValueError:  # already created
        offset = len(h5['_rates/sid'])
    else:
        offset = 0
    order = slice(None)  # no copy
    if isinstance(mon, U32) or num_chunks == 1:  # single chunk
        chunk = mon if isinstance(mon, U32) else 0
        idx_start_stop = [(chunk, offset, offset + len(rates))]
    else:
        if counts is None:
            # sort the rows by chunk, keeping the order inside each chunk;
            # this is a lot more memory-efficient than masking each chunk
            chunks = rates['sid'] % num_chunks
            order = numpy.argsort(chunks, kind='stable')
            counts = numpy.bincount(chunks, minlength=num_chunks)
            del chunks
        stops = offset + numpy.cumsum(counts)
        idx_start_stop = [(c, stop - n, stop) for c, (n, stop)
                          in enumerate(zip(counts, stops)) if n]
    iss = numpy.array(idx_start_stop, getters.slice_dt)
    for field in ('sid', 'gid', 'lid', 'rate'):
        # copy a single field at the time, to save memory
        hdf5.extend(h5['_rates/' + field], rates[field][order])
    hdf5.extend(h5['_rates/slice_by_idx'], iss)
    if newh5:
        fname = h5.filename
        h5.flush()
        h5.close()
        return fname


class Set(set):
    __iadd__ = set.__ior__


def store_ctxs(dstore, rupdata, grp_id, gid, ratios=()):
    """
    Store contexts in the datastore

    :param gid: the gid of the index of rate attribution, stored since the
        contexts of a group have different gids
    :param ratios: a list of pairs (gid, ratios) for the MFD variants
        sharing the contexts, see make_results; they are stored in the
        rup_variants dataset, see read_ctx_by_grp
    """
    nr = len(rupdata)
    start = len(dstore['rup/grp_id'])
    if len(ratios):
        recs = numpy.zeros(len(ratios), VARIANT_DT)
        for rec, (vgid, ratio) in zip(recs, ratios):
            rec['gid'] = vgid
            rec['start'] = start
            rec['stop'] = start + nr
            rec['ratios'] = F32(ratio)
        hdf5.extend(dstore['rup_variants'], recs)
    known = set(rupdata.dtype.names)
    for par in dstore['rup']:
        if par == 'rup_id':
            hdf5.extend(dstore['rup/rup_id'],
                        I64(rupdata['src_id']) * TWO30 + rupdata['rup_id'])
        elif par == 'grp_id':
            hdf5.extend(dstore['rup/grp_id'], numpy.full(nr, grp_id))
        elif par == 'gid':
            hdf5.extend(dstore['rup/gid'], numpy.full(nr, gid, U32))
        elif par == 'probs_occur':
            dstore.hdf5.save_vlen('rup/probs_occur', rupdata[par])
        elif par in known:
            hdf5.extend(dstore['rup/' + par], rupdata[par])
        else:
            hdf5.extend(dstore['rup/' + par], numpy.full(nr, numpy.nan))


#  ########################### task functions ############################ #

def save_rates(rmap, num_chunks, h5, mon=None):
    """
    Store the rates on a file calc_id/task_no.hdf5
    """
    # collecting the arrays is essential for performance, i.e. I measured
    # a 200x speedup in the NVA calculation of BCHydro; the big array is
    # preallocated and filled chunk by chunk, so that the rows are already
    # sorted by chunk and _store does not need to copy them;
    # rmap.gdic maps gid -> column index in rmap.array (shape N, L, G)
    big = numpy.empty(numpy.count_nonzero(rmap.array), rates_dt)
    counts = numpy.zeros(num_chunks, int)  # number of rows per chunk
    chunks = rmap.sids % num_chunks
    start = 0
    for c in range(num_chunks):
        mask = chunks == c
        array, sids = rmap.array[mask], rmap.sids[mask]
        for g, j in rmap.gdic.items():
            arr = to_rates(array, sids, g, j, rmap.level0)
            big[start:start + len(arr)] = arr
            start += len(arr)
            counts[c] += len(arr)
    assert start == len(big), 'there are negative or NaN rates'
    # release the dense array, since the task arguments keep rmap alive
    rmap.array = None
    _store(big, num_chunks, h5, mon, counts)


def read_groups_sitecol(dstore, grp_keys):
    """
    :returns: source groups associated to the keys and site collection
    """
    with dstore.borrow():
        grp = [read_src_group(dstore, grp_id) for grp_id in grp_keys]
        sitecol = dstore['sitecol']
    return grp, sitecol


def baseclassical(grp, tgetter, cmaker, remove_zeros, gids, dstore=None,
                  aggregate=True, monitor=None):
    """
    Wrapper over hazard_curve.classical

    :param remove_zeros: if True the sites with zero rates are removed
    :param aggregate: if False the rates are returned as an array of rates,
        to be stored right away by the master, instead of as a RateMap
        accumulated in the master (see get_rmap)
    """
    if monitor:
        cmaker.init_monitoring(monitor)
    if dstore:
        with dstore.borrow():
            sites = tgetter(dstore['sitecol'], cmaker.ilabel)
    else:
        sites = tgetter
    result = hazard_curve.classical(grp, sites, cmaker)
    if remove_zeros:
        result['rmap'] = result['rmap'].remove_zeros()
    result['rmap'].gid = gids
    if not aggregate:
        rates = result['rmap'].to_array(gids)
        num_chunks = getattr(cmaker.oq, '_num_chunks', None)
        if num_chunks:
            # the rates are stored by the task in calc_dir/task_no.hdf5,
            # so that the master is not blocked storing them; that would
            # starve the workers waiting for the subtasks
            _store(rates, num_chunks, None, cmaker.gmf_mon)
            result['rmap'] = None
        else:
            result['rmap'] = rates
    return result


def group_gids(src_groups, ts2gids):
    """
    :param src_groups: the groups of a CSM built without applying the
        uncertainties
    :param ts2gids: a mapping from ts sets to output gids
    :returns: a dictionary grp_id -> gids, with the gids of all the rates
        each group can produce, i.e. one per set of realizations with the
        same uncertainties
    """
    out = {}
    for grp in src_groups:
        gids = set()
        for src in grp:
            for trt_smrs in src.get_ts_sets():
                gids.update(ts2gids[trt_smrs])
        out[grp.grp_id] = U32(sorted(gids))
    return out


def _task_data(src_groups, grp_ids, ts2gids, full_lt):
    # Build the task-scoped arguments sent to the classical worker.
    groups = [src_groups[i] for i in sorted(grp_ids)]
    sources = [src for grp in groups for src in grp]
    task_ts2gids = {ts: ts2gids[ts] for src in sources
                    for ts in src.get_ts_sets()}
    return task_ts2gids, prepare_bset_values(full_lt, sources)


def groups_gkeys(srcs, grp, cmaker, ts2gids, bset_values):
    """
    :param srcs: the sources of the group grp with the same sets of
        realizations, i.e. grouped either by basename or by subset
    :param grp: the SourceGroup the sources belong to
    :param cmaker: the ContextMaker associated to the group
    :param ts2gids: a mapping from ts sets to output gids
    :param bset_values: uncertainty values for the sources, grouped by
        realization ordinal
    :returns: a generator of (group, gids, gkey) triples, one per set
        of realizations, with the uncertainties applied to the sources;
        gkey is the geometry key of the set (see geometry_key)
    """
    # NB: the uncertainties are applied to the whole group, since
    # correlated branchsets (applyToSources='*') refer to sources outside
    # the base source
    subgrp = copy.copy(grp)
    subgrp.sources = list(srcs)
    for trt_smrs, sg in modified_groups(subgrp, bset_values):
        sources = []
        for src in sg:
            if src.bysrc_unc and src.code in b'AM':
                sources.extend(preclassical.split_source(src))
            else:
                sources.append(src)
        sg.sources = sources
        # the sources modified by the uncertainties are filtered here and
        # not in the preclassical (see filter_mag), since the uncertainties
        # can change the max magnitude
        # NB: filter_mag returns a list of sources, but the group must be
        # returned, since it contains the interdependencies (mutex,
        # cluster, ...) used by RmapMaker
        sg.sources = preclassical.filter_mag(
            sg, cmaker.oq.minimum_magnitude, cmaker.oq.strict)
        if not sg.sources:
            continue
        gids = ts2gids[trt_smrs]
        bvals = bset_values.get(trt_smrs[0] % TWO24, [])
        gkey = geometry_key(srcs, bvals)
        yield sg, gids, gkey


def geometry_key(srcs, bvals):
    """
    :param srcs: the sources of a group with the same sets of realizations
        (see groups_gkeys)
    :param bvals: the (branchset, value) pairs of a set of realizations
    :returns: a hashable key with the geometry-changing branchsets in bvals
        which apply to some of srcs, see lt.GEOMETRY_PRESERVING; two sets
        with the same key have the same geometry for the sources srcs, so
        their MFD variants can be computed together by make_results
    """
    # e.g. logictree/case_18_bis: the sources of 'first' have two keys, one
    # for setLowerSeismDepthAbsolute 10.0 and one for 20.0, with 9 sets each
    # (3 abGR x 3 maxMagGR), i.e. two groups of 9 variants for make_results:
    # (('setLowerSeismDepthAbsolute', '10.0', ids),) and
    # (('setLowerSeismDepthAbsolute', '20.0', ids),), with ids the IDs of
    # the sources of 'first'
    # NB: the key uses the uncertainty type and the affected sources and not
    # the branchset ID, since the same uncertainty with the same value gives
    # the same geometry even if it comes from different branchsets, i.e.
    # from different source models containing the same source
    key = []
    for bset, value in bvals:
        if bset.uncertainty_type in GEOMETRY_PRESERVING:
            continue
        ids = tuple(src.source_id for src in srcs
                    if get_bset_value(bset, value, src)[0])
        if ids:
            key.append((bset.uncertainty_type, repr(value), ids))
    return tuple(key)


def _split_by_mags(pairs):
    """
    :param pairs: a list of (group, gids) pairs with the same geometry
    :returns: a list of lists of pairs, such that in each list the
        magnitudes of every source are a subset of the magnitudes of the
        same source in the pair with the most magnitudes, i.e. the base
        used by make_results; for instance the maxMagGRAbsolute variants
        of a TruncatedGRMFD have nested magnitudes and stay together, while
        the variants with magnitudes missing in the base (see _mag_ratios)
        go in different lists
    """
    supports = []
    for sg, gids in pairs:
        # sources without MFD (e.g. nonparametric), see _rates_by_mag
        # NB: the pairs are kept together, then _make_results fails
        # and they are computed one at a time
        if not all(hasattr(src, 'get_annual_occurrence_rates')
                   for src in sg):
            return [pairs]
        supports.append([set(mags) for mags in mag_support(sg)])
    # the pairs with the most magnitudes come first, so that the first
    # pair of each part is its base and the others are added to the first
    # part containing their magnitudes for every source
    order = sorted(range(len(pairs)),
                   key=lambda i: -sum(len(mags) for mags in supports[i]))
    parts = []  # pairs (base support, indices of the pairs)
    for i in order:
        sup = supports[i]
        for bsup, idxs in parts:
            if len(bsup) == len(sup) and all(
                    mags <= bmags for mags, bmags in zip(sup, bsup)):
                idxs.append(i)
                break
        else:
            parts.append((sup, [i]))
    # keep the original order of the pairs, for reproducibility
    return [[pairs[i] for i in sorted(idxs)]
            for _, idxs in sorted(parts, key=lambda p: min(p[1]))]


def _make_results(pairs, sites, cmaker, remove_zeros, aggregate):
    """
    :param pairs: a list of (group, gids) pairs with the same geometry
    :returns: a list of dictionaries, one per pair, as returned by
        baseclassical, or None if make_results cannot be used
    """
    try:
        dics = make_results([sg for sg, _ in pairs],
                            [cmaker] * len(pairs), sites)
    except (ValueError, FilteredAway):
        # NB: make_results raises a ValueError when the variants
        # cannot be derived from a single base. The cases are: the
        # sources are mutually exclusive or clustered (src_mutex,
        # rup_mutex, cluster); a variant has a magnitude missing in the base
        # (see _mag_ratios, the base is the one with most magnitudes);
        # the variants have a different number of sources, i.e. some
        # sources were filtered away
        return None
    for (_, gids), dic in zip(pairs, dics):
        if 'rup_ratios' in dic:
            # replace the variant index with the gid used by store_ctxs
            dic['rup_ratios'] = [(U32(pairs[v][1]).min(), ratio)
                                 for v, ratio in dic['rup_ratios']]
        dic['rmap'] = dic['rmap'].remove_zeros() \
            if remove_zeros else dic['rmap']
        dic['rmap'].gid = gids
        if not aggregate:
            dic['rmap'] = dic['rmap'].to_array(gids)
    return dics


def _atomic_results(grps, sites, cmaker, gids, remove_zeros, aggregate,
                    merge_atomic):
    # yield the results of the atomic groups collapsed in a single
    # task (see get_allargs and bysrc_results); they contribute to the
    # same RateMap in the master, with the gids of all the
    # realizations; the uncertainties are not applied, which is fine
    # because the sources of an atomic group are nonparametric (the
    # mutex ones must be, since mutually exclusive ruptures are
    # modelled with nonparametric sources)
    if merge_atomic:
        # with many sites there are no rup_data nor mean_rates_by_src
        yield baseclassical(grps, sites, cmaker, remove_zeros, gids,
                            aggregate=aggregate)
    else:
        # one result per group, since the rates are attributed to the
        # source of each result (see 'basename' in RmapMaker.make) and
        # the rup_data of different groups cannot be concatenated
        # (different shapes of probs_occur); the groups are
        # independent, so the sum of the results is the same;
        # tested in classical/case_27_other and disagg/case_18
        for grp in grps:
            yield baseclassical([grp], sites, cmaker, remove_zeros, gids,
                                aggregate=aggregate)


def bysrc_results(grps, sites, cmaker, ts2gids, bset_values, remove_zeros,
                  aggregate=True, merge_atomic=True):
    """
    Yield the results of a classical task as RateMaps: the CSM is built without
    applying the uncertainties, so groups_gkeys applies them one
    set of realizations at a time. The context maker computes local GSIM
    columns; ts2gids maps these columns to their output gids.

    :param grps: the source groups of the task
    :param sites: the sites of the task
    :param cmaker: the ContextMaker associated to the groups
    :param ts2gids: a mapping from ts sets to output gids
    :param bset_values: uncertainty values for the sources, grouped by
        realization ordinal
    :param remove_zeros: if True the sites with zero rates are removed
    :param aggregate: if False the rates are returned as arrays of rates,
        stored right away by the master, see baseclassical
    :param merge_atomic: if True the atomic groups of the task are
        returned in a single result, otherwise in a result per group
    """
    if len(grps) > 1:
        # get_allargs batches only atomic groups without uncertainties,
        # all sharing the same single ts set.
        [ts] = grps[0][0].get_ts_sets()
        gids = ts2gids[ts]
        yield from _atomic_results(grps, sites, cmaker, gids, remove_zeros,
                                   aggregate, merge_atomic)
        return
    grp = grps[0]
    if grp.atomic:
        # the sources of an atomic group are mutually exclusive, so they
        # must be computed together; disagg_by_src works since the atomic
        # group contains a single source 'case' (mutex combination of
        # case:01, case:02), see case_27
        srcblocks = [list(grp)]
    elif cmaker.oq.disagg_by_src:
        # the rates must be attributed to the single source computing
        # them, see the 'basename' key in RmapMaker.make
        srcblocks = groupby(grp, valid.basename).values()
    else:
        # the sources with the same sets of realizations, i.e. with the
        # same uncertainties, are computed together; otherwise there
        # would be a RateMap per source and with many sites that would be
        # extremely slow (share_small)
        srcblocks = groupby(grp, operator.methodcaller('get_ts_sets')).values()
    for srcs in srcblocks:
        # for the demo LogicTreeCase2ClassicalPSHA srcs is
        # [<AreaSource first>] and then [<SimpleFaultSource second>]
        triples = list(groups_gkeys(srcs, grp, cmaker, ts2gids,
                                    bset_values))
        # the sets with the same geometry key have the same geometry, so
        # their MFD variants are computed together by make_results (see
        # geometry_key); the other sets are computed one at a time
        # For case_18/job_bis.ini (one point source, 3x3x2 realizations) all
        # the 18 pairs are fast and form two groups of 9: the branchset
        # setLowerSeismDepthAbsolute is not geometry-preserving, so the
        # depths 10.0 and 20.0 give two geometry keys, each shared by the
        # 9 sets of the abGR x maxMagGR branches (3 x 3)
        # sorted(bykey) = [(('bs6', '10.0'),), (('bs6', '20.0'),)]
        bykey = {}
        for sg, gids, gkey in triples:
            bykey.setdefault(gkey, []).append((sg, gids))
        slow = []
        # for case_25 (one site, so few=True) each pair is a source
        # restricted to one set of realizations (one gid).
        # The fast pairs are the ones sharing the geometry key with at
        # least one other pair, with magnitudes contained in the ones of
        # the base (see _split_by_mags), computed together by _make_results
        # in groups of 2-6; the other pairs are slow and are computed one
        # at a time by baseclassical.
        # Area sources (split in PointSources, *-bkg): 21 fast, 1 slow
        # (alt3-NVA-AB-bkg). Fault sources (SimpleFaultSource): 36 fast.
        for pairs in bykey.values():
            # make_results needs the magnitudes of every variant to be a
            # subset of the magnitudes of the base (see _split_by_mags)
            for part in _split_by_mags(pairs):
                dics = _make_results(
                    part, sites, cmaker, remove_zeros, aggregate) \
                    if len(part) > 1 else None
                if dics is None:
                    slow.extend(part)
                else:
                    yield from dics
        for sg, gids in slow:
            yield baseclassical(
                sg, sites, cmaker, remove_zeros, gids, aggregate=aggregate)


# a classical task with many sites is split in NSUBTILES subtiles; the
# other subtiles are sent as subtasks only if the first one takes more
# than split_time seconds, see _split_by_sites
NSUBTILES = 4


# sort the task arguments by decreasing weight and set the last argument
# (tail) to True for the tasks after the first num_cores, i.e. the ones
# submitted when a core becomes free: they can be split in subtasks to
# shorten the tail of the calculation; the first ones start all together
# and are not split, since the subtasks have an overhead (the ruptures
# and the contexts are built again)
def _heaviest_first_with_tail(allargs, weights):
    allargs = parallel.heaviest_first(allargs, weights)
    for i in range(parallel.num_cores, len(allargs)):
        allargs[i] = allargs[i][:-1] + (True,)
    return allargs


# weight of the task of a tile of the block grp_key with weight w; each tile
# of a multifault block rebuilds all the ruptures of the block (the tiles
# are defined in SourceGroup.split_sg), so its weight is not divided by the
# number of tiles: otherwise the multifault tiles, which are slow, would
# look light and start last (the weights only decide the order of the tasks)
def _tile_weight(src_groups, grp_key, w, ntiles):
    grp = src_groups[int(grp_key.split('-')[0])]
    return w if grp.multifault else w / ntiles


def read_task_input(grp_keys, tilegetter, cmaker, dstore, monitor):
    """Read source groups and sites for a classical task."""
    cmaker.init_monitoring(monitor)
    # grp_keys is multiple only for JPN and New Madrid groups.
    grps, sitecol = read_groups_sitecol(dstore, grp_keys)
    # The keys are plain strings and do not carry the task weight.
    monitor.weight = sum(grp.weight for grp in grps)
    # Site labels select the GSIMs and sites, not the output routing.
    return grps, tilegetter(sitecol, cmaker.ilabel)


def classical_bysrc(grp_keys, tilegetter, cmaker, ts2gids, bset_values,
                    dstore, tail, monitor):
    """
    Call the classical calculator in hazardlib with few sites, i.e. with
    disagg_by_src or with at most max_sites_disagg sites. `grp_keys`
    contains always a single element except in the case of multiple
    atomic groups.

    The rates are returned as RateMaps, accumulated in a RateMap in the
    master (see get_rmap), and the sites with zero rates are not removed,
    otherwise AELO for JPN will break.
    """
    grps, sites = read_task_input(
        grp_keys, tilegetter, cmaker, dstore, monitor)
    # the RateMap in the master is the one of the first group (see
    # get_rmap), also for the results of the other atomic groups
    rmap_id = int(grp_keys[0].split('-')[0])
    for dic in bysrc_results(grps, sites, cmaker, ts2gids, bset_values,
                             remove_zeros=False, merge_atomic=False):
        dic['rmap_id'] = rmap_id
        if cmaker.oq.disagg_by_src:
            # Reduce packet sizes to avoid hanging ZMQ due to lost packets.
            rup_data = dic.pop('rup_data')
            ratios = dic.pop('rup_ratios', ())  # see make_results
            if len(rup_data):
                max_rows = max(1, 32 * 1024**2 // rup_data.dtype.itemsize)
                grp_id = dic['source_data']['grp_id'][0]
                # The first gid labels the contexts shared by all GSIMs
                # of this realization set; the rmap retains all gids.
                gid = dic['rmap'].gid.min()
                for slc in general.gen_slices(0, len(rup_data), max_rows):
                    yield dict(rup_data=rup_data[slc], grp_id=grp_id, gid=gid,
                               rup_ratios=[(g, r[slc]) for g, r in ratios])
        yield dic


def classical(grp_keys, tilegetter, cmaker, ts2gids, bset_values,
              dstore, tail, monitor):
    """
    Call the classical calculator in hazardlib with many sites.
    `grp_keys` contains always a single element except in the case of
    multiple atomic groups. If `tail` is true, i.e. the task is one of the
    last ones, it can be split in subtasks (see _split_by_sites).

    The rates of a task whose groups are not split in blocks are returned
    as arrays of rates, stored right away by the master, while the rates
    of the other tasks are accumulated in a RateMap in the master; the
    sites with zero rates are removed.
    """
    grps, sites = read_task_input(
        grp_keys, tilegetter, cmaker, dstore, monitor)
    remove_zeros = True  # reduce the size of the arrays of rates
    aggregate = any('-' in grp_key for grp_key in grp_keys)
    # NB: the blocks with a single source can be split too, since the
    # subtasks split the sites, not the sources
    unsplit = len(grps) != 1 or grps[0].multifault
    bysrc = any(src.bysrc_unc for src in grps[0])
    # NB: the sources are split in blocks by time only if the rates are
    # accumulated in a RateMap in the master, i.e. if the groups are
    # already split in blocks
    if unsplit or bysrc or not aggregate or not tail:
        yield from bysrc_results(grps, sites, cmaker, ts2gids, bset_values,
                                 remove_zeros, aggregate)
        return
    # NB: multifaults are not split to avoid transferring the dparam cache
    # bysrc is false here: the sources have no uncertainties and one ts set.
    [ts] = grps[0][0].get_ts_sets()
    gids = ts2gids[ts]
    yield from _split_by_sites(list(grps[0]), sites, tilegetter, cmaker,
                               gids, dstore, aggregate)


def _subtile(tilegetter, j):
    # the j-th of NSUBTILES subtiles of the given tile, i.e. the sites with
    # sid % (ntiles * NSUBTILES) == tileno + j * ntiles
    return TileGetter(tilegetter.tileno + j * tilegetter.ntiles,
                      tilegetter.ntiles * NSUBTILES)


def _split_by_sites(srcs, sites, tilegetter, cmaker, gids, dstore, aggregate):
    # the first of NSUBTILES subtiles of the sites is computed here,
    # measuring the time dt; if dt is less than split_time the rest of the
    # sites is computed here too, otherwise each of the other subtiles is
    # sent as a subtask taking around dt, so that there are no subtasks
    # shorter than split_time; the sources are not split, so that the
    # bytes sent to the master do not increase; the ruptures and the
    # contexts are built again in each subtask, which is why only the
    # last tasks are split
    tile0 = _subtile(tilegetter, 0)
    t0 = time.time()
    yield baseclassical(srcs, tile0(sites), cmaker, True, gids,
                        aggregate=aggregate)
    if time.time() - t0 < cmaker.oq.split_time:
        rest = sites.filtered(numpy.flatnonzero(
            sites.sids % tile0.ntiles != tile0.tileno))
        yield baseclassical(srcs, rest, cmaker, True, gids,
                            aggregate=aggregate)
        return
    # NB: the tasks generated below are called baseclassical, i.e. they
    # have a different name than the Starmap (classical), but their busy
    # times are summed to the classical ones in the starmap_info dataset;
    # this is what repairs the stragglers when the initial split
    # underestimates the cost of a group. The split is not triggered by
    # the tests, since they have few sites; the reference test is
    # classical/share_small in oq-risk-tests (split_time = 2). NB: aggregate
    # is passed explicitly, so that the monitor appended by the Starmap
    # ends up in the monitor argument; otherwise the performance info of
    # the subtasks (computing mean_std, get_poes, ...) would be lost
    for j in range(1, NSUBTILES):
        yield (baseclassical, srcs, _subtile(tilegetter, j), cmaker, True,
               gids, dstore, aggregate)


# for instance for New Zealand G~1000 while R[full_enum]~1_000_000
# i.e. passing the gweights reduces the data transfer by 1000 times
# NB: fast_mean is used only if there are no site_labels
def fast_mean(pgetter, monitor=parallel.Monitor()):
    """
    :param pgetter: a :class:`openquake.commonlib.getters.MapGetter`
    :param gweights: an array of Gt weights
    :returns: a dictionary kind -> MapArray
    """
    pgetter.init()  # 99% of the time is spent reading the rates
    hcurves = pgetter.get_fast_mean()
    pmap_by_kind = {'hcurves-stats': [hcurves]}
    if pgetter.poes:
        # computing the hmaps is very fast too
        pmap_by_kind['hmaps-stats'] = make_hmaps(
            pmap_by_kind['hcurves-stats'], pgetter.imtls, pgetter.poes)
    if pgetter.R == 1:
        # Individual outputs are always created for a single realization,
        # whose curves and maps coincide with the mean.
        pmap_by_kind['hcurves-rlzs'] = pmap_by_kind['hcurves-stats']
        if pgetter.poes:
            pmap_by_kind['hmaps-rlzs'] = pmap_by_kind['hmaps-stats']
    return pmap_by_kind


def postclassical(pgetter, hstats, individual_rlzs, amplifier, monitor):
    """
    :param pgetter: a :class:`openquake.commonlib.getters.MapGetter`
    :param hstats: a list of pairs (statname, statfunc)
    :param individual_rlzs: if True, also build the individual curves
    :param amplifier: an AmplificationLogicTree or None
    :param monitor: instance of Monitor
    :returns: a dictionary kind -> MapArray

    The "kind" is a string of the form 'rlz-XXX' or 'mean' of 'quantile-XXX'
    used to specify the kind of output.
    """
    with monitor('reading rates', measuremem=True):
        pgetter.init()

    if amplifier:
        # AmplificationLogicTree: single branch (plain CSV) or amp-LT branches;
        # AmplificationLogicTree.amplify() picks the right branch per rlz
        # amplification is meant for few sites
        with hdf5.File(pgetter.filenames[0], 'r') as f:
            ampcode = f['sitecol'].complete.ampcode
        # switch imtls from rock IMT grid to the soil intensity grid
        imtls = DictArray({imt: amplifier.amplevels
                           for imt in pgetter.imtls})
    else:
        imtls = pgetter.imtls
    poes, sids = pgetter.poes, U32(pgetter.sids)
    M = len(imtls)
    L = imtls.size
    L1 = L // M
    R = pgetter.R
    S = len(hstats)
    pmap_by_kind = {}
    if R == 1 or individual_rlzs:
        pmap_by_kind['hcurves-rlzs'] = [
            MapArray(sids, M, L1).fill(0) for r in range(R)]
    if hstats:
        pmap_by_kind['hcurves-stats'] = [
            MapArray(sids, M, L1).fill(0) for r in range(S)]
    with monitor('compute stats', measuremem=False):
        sidx = pgetter.sid2idx  # same positions as in pgetter.array
        for sid in sids:
            idx = sidx[sid]
            rates = pgetter.get_rates(sid)  # rock rates, shape (L, R)
            pc = to_probs(rates)
            if amplifier:
                # rock -> soil; with amp-LT each column uses its branch AF
                pc = amplifier.amplify(ampcode[sid], pc)
                # NB: the hcurve now has soil levels != IMT levels
            if pc.sum() == 0:  # no data
                continue
            if R == 1 or individual_rlzs:
                for r in range(R):
                    pmap_by_kind['hcurves-rlzs'][r].array[idx] = (
                        pc[:, r].reshape(M, L1))
            if hstats:
                if len(pgetter.ilabels):
                    wget = pgetter.wgets[pgetter.ilabels[sid]]
                else:
                    wget = pgetter.wgets[0]
                for s, (statname, stat) in enumerate(hstats.items()):
                    if pgetter.use_rates and not amplifier:
                        sc = getters.build_stat_curve_from_rates(
                            rates, imtls, stat, wget)
                    else:
                        # Amplification operates in probability space.
                        sc = getters.build_stat_curve(
                            pc, imtls, stat, wget, pgetter.use_rates)
                    arr = sc.reshape(M, L1)
                    pmap_by_kind['hcurves-stats'][s].array[idx] = arr

    if poes and (R == 1 or individual_rlzs):
        pmap_by_kind['hmaps-rlzs'] = make_hmaps(
            pmap_by_kind['hcurves-rlzs'], imtls, poes)
    if poes and hstats:
        pmap_by_kind['hmaps-stats'] = make_hmaps(
            pmap_by_kind['hcurves-stats'], imtls, poes)
    return pmap_by_kind


def make_hmap_png(hmap, lons, lats):
    """
    :param hmap:
        a dictionary with keys calc_id, m, p, imt, poe, inv_time, array
    :param lons: an array of longitudes
    :param lats: an array of latitudes
    :returns: an Image object containing the hazard map
    """
    os.environ['MPLBACKEND'] = 'Agg'  # headless plotting
    import matplotlib.pyplot as plt
    fig = plt.figure()
    ax = fig.add_subplot(111)
    ax.grid(True)
    ax.set_title('hmap for IMT=%(imt)s, poe=%(poe)s\ncalculation %(calc_id)d,'
                 'inv_time=%(inv_time)dy' % hmap)
    ax.set_xlabel('Longitude')
    ax.set_ylabel('Latitude')
    # Skipping marker outlines makes benchmark PNG rendering 2.4x faster.
    coll = ax.scatter(lons, lats, c=hmap['array'], cmap='jet', linewidths=0)
    plt.colorbar(coll)
    bio = io.BytesIO()
    plt.savefig(bio, format='png')
    return dict(img=Image.open(bio), m=hmap['m'], p=hmap['p'])


# used in in disagg_by_src
def get_rates(rmap, gweights, itime):
    """
    :param rmap: a MapArray
    :param gweights: weights of shape (Gt, M), in the order of oq.imtls
    :param itime: investigation time used to convert to annual rates
    :returns: an array of rates of shape (N, M, L1)
    """
    weights = gweights[rmap.gid]
    G, M = weights.shape
    rates = rmap.array.reshape((len(rmap.array), M, -1, G))
    return numpy.einsum('nmlg,gm->nml', rates, weights) / itime


def store_mean_rates_by_src(dstore, srcidx, dic):
    """
    Store data inside mean_rates_by_src with shape (N, M, L1, Ns)
    """
    mean_rates_by_src = dstore['mean_rates_by_src/array'][()]
    for key, rates in dic.items():
        if isinstance(key, str):
            # in case of mean_rates_by_src key is a source ID
            idx = srcidx[valid.corename(key)]
            mean_rates_by_src[..., idx] += rates
    dstore['mean_rates_by_src/array'][:] = mean_rates_by_src
    return mean_rates_by_src


@base.calculators.add('classical')
class ClassicalCalculator(base.HazardCalculator):
    """
    Classical PSHA calculator
    """
    core_task = classical
    precalc = 'preclassical'
    accept_precalc = ['preclassical', 'classical']
    SLOW_TASK_ERROR = False
    MIN_EFFICIENCY = .7  # mean / max of the busy times per core

    def agg_dicts(self, acc, dic):
        """
        Aggregate dictionaries of hazard curves by updating the accumulator.

        :param acc: accumulator dictionary
        :param dic: rates and source statistics, or rupture data
        """
        # NB: dic should be a dictionary, but when the calculation dies
        # for an OOM it can become None, thus giving a very confusing error
        if dic is None:
            raise MemoryError('You ran out of memory!')
        elif 'rmap' not in dic:
            if self.few_sites:
                with self.monitor('saving rup_data'):
                    store_ctxs(self.datastore, dic['rup_data'], dic['grp_id'],
                               dic['gid'], dic.get('rup_ratios', ()))
            return acc
        elif not dic['source_data']:
            # all the sources were filtered out
            return acc

        sdata = dic.pop('source_data')
        grp_id = sdata['grp_id'][0]
        self.source_data += sdata
        self.rel_ruptures[grp_id] += sum(sdata['nrupts'])
        self.cfactor += dic.pop('cfactor')
        self.dparam_mb = max(dic.pop('dparam_mb'), self.dparam_mb)
        self.source_mb = max(dic.pop('source_mb'), self.source_mb)

        # store rup_data if there are few sites
        if self.few_sites and len(dic.get('rup_data', ())):
            with self.monitor('saving rup_data'):
                # NB: each result has its own gid, see bysrc_results
                store_ctxs(self.datastore, dic['rup_data'], grp_id,
                           dic['rmap'].gid.min(), dic.pop('rup_ratios', ()))

        rmap = dic.pop('rmap', None)
        source_id = dic.pop('basename', '')  # non-empty for disagg_by_src
        if source_id:
            # accumulate the rates for the given source
            oq = self.oqparam
            acc[source_id] += get_rates(
                rmap, self.gweights, oq.investigation_time)
        if rmap is None:
            # already stored in the workers, case_22
            pass
        elif isinstance(rmap, numpy.ndarray):
            # store the rates
            with self.monitor('storing rates', measuremem=True):
                chunkno = dic.get('chunkno')  # None with the current impl.
                _store(rmap, self.num_chunks, self.datastore, chunkno)
        else:
            # aggregating rates is ultra-fast compared to storing; NB: the
            # results of the atomic groups go in the RateMap of the first
            # group of the task, see classical_bysrc
            self.rmap[dic.pop('rmap_id', grp_id)] += rmap
        return acc

    def create_rup(self):
        """
        Create the rup datasets *before* starting the calculation
        """
        params = {'grp_id', 'gid', 'occurrence_rate', 'clon', 'clat', 'cdep',
                  'rrup', 'probs_occur', 'sids', 'src_id', 'rup_id', 'weight'}
        for label, cmakers in self.cmdict.items():
            for cm in cmakers:
                params.update(cm.REQUIRES_RUPTURE_PARAMETERS)
                params.update(cm.REQUIRES_DISTANCES)
        if self.few_sites:
            descr = []  # (param, dt)
            for param in sorted(params):
                if param == 'sids':
                    dt = U16  # storing only for few sites
                elif param == 'probs_occur':
                    dt = hdf5.vfloat64
                elif param in ('src_id', 'gid'):
                    dt = U32
                elif param == 'rup_id':
                    dt = I64
                elif param == 'grp_id':
                    dt = U16
                else:
                    dt = F32
                descr.append((param, dt))
            self.datastore.create_df('rup', descr, 'gzip')
            # the MFD variants sharing the contexts, see store_ctxs
            self.datastore.create_dset('rup_variants', VARIANT_DT)
            # NB: the gid is the gid of the index of rate attribution,
            # stored since the contexts of a group have different gids,
            # i.e. the same rupture is stored once per index of rate
            # attribution, see store_ctxs
        # NB: the relevant ruptures are less than the effective ruptures,
        # which are a preclassical concept

    def init_poes(self):
        oq = self.oqparam
        full_lt_by_label = read_full_lt_by_label(self.datastore, self.full_lt)
        trt_smrs = self.datastore['trt_smrs'][:]
        # Output numbering belongs to ts2gids, not to the cmakers.
        ds = self.datastore.parent or self.datastore
        unc_ts_sets = read_unc_ts_sets(ds)
        self.cmdict = {label: build_cmakers(trt_smrs, full_lt, oq)
                       for label, full_lt in full_lt_by_label.items()}
        if 'delta_rates' in self.datastore:  # aftershock
            drgetter = getters.DeltaRatesGetter(self.datastore)
            for cmakers in self.cmdict.values():
                for cmaker in cmakers:
                    cmaker.deltagetter = drgetter

        parent = self.datastore.parent
        if parent:
            # tested in case_43
            self.max_weight = preclassical.store_csm(
                self.datastore, self.csm, self.sitecol,
                self.cmdict['Default'])

        # [0] contexts after collapsing, [1] removed by collapse_precision,
        # [2] contexts before collapse_precision for the gridding baseline,
        # [3] contexts saved by the variant sources optimization,
        # [4] estimated contexts of the gridded sources without gridding
        self.cfactor = numpy.zeros(5)
        self.dparam_mb = 0
        self.source_mb = 0
        self.rel_ruptures = AccumDict(accum=0)  # grp_id -> rel_ruptures
        if oq.disagg_by_src:
            # disagg_by_src uses a single site label, checked in _pre_execute.
            # Select each IMT's weights, including the default for other IMTs.
            ilabel = self.sitecol.ilabel[0] if oq.site_labels else 0
            full_lt = list(full_lt_by_label.values())[ilabel]
            weights = full_lt.g_weights(unc_ts_sets)
            wget = full_lt.gsim_lt.wget
            self.gweights = numpy.array(
                [wget(weights, imt) for imt in oq.imtls]).T
            M = len(oq.imtls)
            L1 = oq.imtls.size // M
            sources = self.csm.get_basenames()
            mean_rates_by_src = numpy.zeros((self.N, M, L1, len(sources)))
            dic = dict(shape_descr=['site_id', 'imt', 'lvl', 'src_id'],
                       site_id=self.N, imt=list(oq.imtls),
                       lvl=L1, src_id=numpy.array(sources))
            self.datastore['mean_rates_by_src'] = hdf5.ArrayWrapper(
                mean_rates_by_src, dic)

        self.num_chunks = getters.get_num_chunks(self.datastore)
        logging.info('Using num_chunks=%d%s', self.num_chunks,
                     ' and the fast_mean algorithm' if oq.fastmean else '')

        # create empty dataframes
        self.datastore.create_df(
            '_rates', [(n, rates_dt[n]) for n in rates_dt.names], GZIP)
        self.datastore.create_dset('_rates/slice_by_idx', getters.slice_dt)

    def check_memory(self, N, L, maxw):
        """
        Log the memory required to receive the largest MapArray,
        assuming all sites are affected (upper limit)
        """
        num_gs = [len(cm.gsims) for cm in self.cmdict['Default']]
        size = max(num_gs) * N * L * 4
        avail = min(psutil.virtual_memory().available, config.memory.limit)
        if avail < size:
            raise MemoryError(
                'You have only %s of free RAM' % humansize(avail))

    def execute(self):
        """
        Run in parallel `core_task(sources, sitecol, monitor)`, by
        parallelizing on the sources according to their weight and
        tectonic region type.
        """
        oq = self.oqparam
        if oq.hazard_calculation_id:
            logging.info('Reading from parent calculation')
            parent = self.datastore.parent
            self.full_lt = parent['full_lt']
            self.csm = read_csm(parent, self.full_lt)
            self.datastore['source_info'] = parent['source_info'][:]
            oq.mags_by_trt = {
                trt: general.decode(dset[:])
                for trt, dset in parent['source_mags'].items()}
            if 'source_data' in parent and not os.environ.get('OQ_TASK_NO'):
                # execute finished correctly, repeat post-processing only
                self.build_curves_maps()
                return {}

        self.init_poes()
        self.srcidx = {
            name: i for i, name in enumerate(self.csm.get_basenames())}
        rlzs = self.R == 1 or oq.individual_rlzs
        if not rlzs and not oq.hazard_stats():
            raise InvalidFile('%(job_ini)s: you disabled all statistics',
                              oq.inputs)
        self.source_data = AccumDict(accum=[])
        ds = self._pre_execute()
        self._execute(ds)
        if self.cfactor[0] == 0:
            if self.N == 1:
                logging.error('The site is far from all seismic sources'
                              ' included in the hazard model')
            else:
                raise RuntimeError('The sites are far from all seismic sources'
                                   ' included in the hazard model')
        else:
            self.store_grid()
            self.log_cfactor()
        self.store_info()
        if self.dparam_mb > 1:
            logging.info('maximum size of the dparam cache=%.1f MB',
                         self.dparam_mb)
            logging.info('maximum size of the multifaults=%.1f MB',
                         self.source_mb)
        self.build_curves_maps()
        # NB: the sanity check must come after build_curves_maps, since it
        # needs hcurves-stats; the amplified curves have different levels;
        # it would catch the bug in classical/case_06_disagg_by_src
        if (oq.disagg_by_src and oq.use_rates and self.N == 1
                and not self.amplifier):
            self.check_mean_rates(
                self.datastore['mean_rates_by_src/array'][()])
        return True

    def store_grid(self):
        """
        Store in the nctxs dataset the contexts after collapse_precision
        in the 'collapsed' field, the contexts of the gridded point sources
        before collapse_precision in the 'gridded' field and the contexts
        without the variant sources optimization in the 'separate' field,
        see contexts.py. The 'exact' field is set to the estimated contexts
        of the gridded point sources without gridding, if any (see
        contexts.point._count_nogrid); otherwise, if collapse_precision or
        ps_grid_spacing is set and there is no estimate in the 'exact'
        field, it is set to the contexts before collapse_precision,
        counted for all source types.
        """
        after, removed, gridded, saved, nogrid = self.cfactor
        est = numpy.zeros(1, preclassical.CTX_EST)
        if 'nctxs' in self.datastore:
            # NB: the dataset can lack some fields, if it was stored by
            # an older version of the engine
            old = self.datastore['nctxs'][()]
            for name in old.dtype.names:
                est[name] = old[name]
        est['gridded'] = int(gridded)
        est['collapsed'] = int(after)
        est['separate'] = int(after + saved)
        oq = self.oqparam
        if nogrid:
            est['exact'] = int(nogrid)
        elif ((oq.collapse_precision or oq.ps_grid_spacing)
                and est['exact'][0] == 0):
            est['exact'] = int(after + removed)
        self.datastore['nctxs'] = est

    def log_cfactor(self):
        """
        Log the overall context reduction, including point-source gridding
        and the reduction due to the pointsource_distance approximation.
        Warn when collapse_precision removes fewer than 10% of contexts.
        Log the reduction due to the variant sources optimization, if any.
        """
        after, removed, gridded, saved, _nogrid = self.cfactor
        before = after + removed
        # reduction by collapse_precision and magnitude_rounding (NB: the
        # rounding is counted only for the point sources, since the faults
        # are rounded in preclassical)
        collapse = before / after
        oq = self.oqparam
        if oq.magnitude_rounding and oq.collapse_precision:
            label = 'rounding and collapse'
        elif oq.magnitude_rounding:
            label = 'rounding'
        else:
            label = 'collapse'
        # NB: the estimates are zero when not computed, see CTX_EST
        psdist, exact, grid = 0, 0, 0
        if 'nctxs' in self.datastore:
            est = self.datastore['nctxs'][0]
            psdist, exact, grid = est['psd100'], est['exact'], est['gridded']
        estimated = grid > 0  # the gridded sources have been estimated
        if psdist > 0 and not estimated:
            # pointsource_distance approximation without gridding, see
            # contexts.point.count_psdist: contexts with PSD_EXACT over
            # the others
            psd = exact / psdist
            logging.info('cfactor = {:_d}, reduction factor {:.2f} '
                         '(psdist {:.2f} x {} {:.2f})'.format(
                             int(after), psd * collapse, psd, label,
                             collapse))
        elif estimated:
            # Replace only the gridded sources' original context count;
            # other sources and their precision reduction remain included.
            factor = (before + max(float(exact) - gridded, 0.)) / before
            if oq.collapse_precision or oq.magnitude_rounding:
                logging.info('cfactor = {:_d}, estimated reduction factor '
                             '{:.2f} (gridding {:.2f} x {} {:.2f})'
                             .format(int(after), factor * collapse, factor,
                                     label, collapse))
            else:
                logging.info('cfactor = {:_d}, estimated reduction factor '
                             '{:.2f} (gridding)'.format(int(after), factor))
        else:
            logging.info('cfactor = {:_d}, reduction factor {:.2f}'.format(
                int(after), collapse))
        if (oq.collapse_precision and removed < .1 * before and
                not oq.magnitude_rounding):
            logging.warning(
                'collapse_precision removed only %.1f%% of contexts; '
                'collapse_precision should be turned off',
                100 * removed / before)
        if saved:  # see the 'separate' field of the nctxs dataset
            logging.info('The variant sources optimization reduced the '
                         'contexts from {:_d} to {:_d}, a factor {:.2f}'
                         .format(int(after + saved), int(after),
                                 (after + saved) / after))

    def _pre_execute(self):
        oq = self.oqparam
        if 'ilabel' in self.sitecol.array.dtype.names and not oq.site_labels:
            logging.warning('The site model has a field `ilabel` but it will '
                            'be ignored since site_labels is missing in %s',
                            oq.inputs['job_ini'])
        if oq.disagg_by_src and oq.site_labels:
            assert len(numpy.unique(self.sitecol.ilabel)) == 1, \
                'disagg_by_src not supported on splittable site collection'
        if oq.disagg_by_src and oq.ps_grid_spacing and not self.few_sites:
            # with few sites the rates are computed one source at a time,
            # so the gridded point sources are not mixed with other sources
            raise ValueError('disagg_by_src with ps_grid_spacing requires '
                             'less than max_sites_disagg sites')
        if 'sitecol' in self.datastore.parent:
            ds = self.datastore.parent
        else:
            ds = self.datastore
        self.create_rup()  # create the rup/ datasets BEFORE swmr_on()
        return ds

    def get_rmap(self, grp_id, gids):
        """
        :param grp_id: the id of the group
        :param gids: a dictionary grp_id -> gids, with the gids of all the
            rates the group can produce, see group_gids
        :returns: the RateMap of the group, created if not existing

        NB: a RateMap is huge (550 MB in usa23) and must be created once
        per group: the atomic groups of a gid are split in blocks with
        different grp_keys[0], but they all contribute to the RateMap of
        the first group
        """
        if grp_id not in self.rmap:
            self.rmap[grp_id] = RateMap(
                self.sitecol.sids, self.oqparam.imtls.size, gids[grp_id])
        return self.rmap[grp_id]

    def _execute(self, ds):
        oq = self.oqparam
        allargs = []
        weights = []  # estimated weight of each task
        self.rmap = {}
        # Compile routing once, independently of site labels and weights.
        unc_ts_sets = read_unc_ts_sets(ds)
        ts2gids = dict(zip(unc_ts_sets,
                           self.full_lt.get_gids(unc_ts_sets)))
        # in the case of many sites produce half the tasks
        data = get_allargs(self.csm, self.cmdict, self.sitecol,
                           self.max_weight, self.num_chunks)
        maxtiles = 1
        num_blocks = 0
        gids = group_gids(self.csm.src_groups, ts2gids)
        for cmaker, tilegetters, grp_keys, atomic, grp_weights in data:
            num_blocks += sum('-' in key for key in grp_keys)
            # the rates are accumulated in a RateMap in the master, unless
            # the task returns an array of rates, i.e. unless there are
            # many sites and the groups are not split in blocks
            if self.few_sites or oq.disagg_by_src or len(grp_keys) > 1:
                self.get_rmap(int(grp_keys[0].split('-')[0]), gids)
            if self.few_sites or oq.disagg_by_src:
                # NB: a group discarded by the prefiltering has no tiles
                # at all, which is fine since it produces no rate; however
                # two or more tiles would silently corrupt disagg_by_src,
                # also with site labels (see get_rates)
                assert len(tilegetters) <= 1, (
                    'disagg_by_src has %d tiles for group %s'
                    % (len(tilegetters), grp_keys))
            grp_ids = {int(key.split('-')[0]) for key in grp_keys}
            task_ts2gids, bset_values = _task_data(
                self.csm.src_groups, grp_ids, ts2gids, self.full_lt)
            for tgetter in tilegetters:
                if len(tgetter(self.sitecol, cmaker.ilabel)) == 0:
                    # can happen for some ilabel
                    pass
                elif atomic:
                    # JPN, send the grp_keys together, they will all send
                    # rates to the RateMap associated to the first grp_id
                    allargs.append((grp_keys, tgetter, cmaker,
                                    task_ts2gids, bset_values, ds, False))
                    weights.append(sum(grp_weights) / len(tilegetters))
                else:
                    # send a grp_key at the time
                    for grp_key, w in zip(grp_keys, grp_weights):
                        allargs.append(([grp_key], tgetter, cmaker,
                                        task_ts2gids, bset_values, ds,
                                        False))
                        weights.append(_tile_weight(
                            self.csm.src_groups, grp_key, w, len(tilegetters)))
            maxtiles = max(maxtiles, len(tilegetters))
        allargs = _heaviest_first_with_tail(allargs, weights)
        # the arrays of rates are stored by the tasks, see baseclassical
        oq._num_chunks = self.num_chunks
        logging.warning('This is a calculation with %d tasks, maxtiles=%d, '
                        'num_blocks=%d', len(allargs), maxtiles, num_blocks)

        # save grp_keys by task
        keys = numpy.array([' '.join(args[0]).encode('ascii')
                            for args in allargs])
        self.datastore.create_dset('grp_keys', keys)

        # log info about the heavy sources
        srcs = [src for src in self.csm.get_sources() if src.weight]
        maxsrc = max(srcs, key=lambda s: s.weight)
        logging.info('Heaviest: %s', maxsrc)

        self.datastore.swmr_on()  # must come before the Starmap
        OQ_TASK_NO = os.environ.get('OQ_TASK_NO', '')
        if OQ_TASK_NO:
            allargs = [allargs[int(OQ_TASK_NO)]]
        if self.few_sites or oq.disagg_by_src:
            smap = parallel.Starmap(
                classical_bysrc, allargs, h5=self.datastore.hdf5)
        else:
            smap = parallel.Starmap(classical, allargs, h5=self.datastore.hdf5)
        acc = smap.reduce(self.agg_dicts, AccumDict(accum=0.))
        self._post_execute(acc)

    def _post_execute(self, acc):
        # save the rates and performs some checks
        oq = self.oqparam
        size_mb = sum(rmap.size_mb for rmap in self.rmap.values())
        if size_mb > 100:
            # tested in performance.zip
            L1 = oq.imtls.size // len(oq.imtls)
            with self.datastore.reopen('r'):  # read-only while saving
                savemap = parallel.Starmap(
                    save_rates, h5=self.datastore, perf='memory',
                    distribute='processpool')
                for grp_id, rmap in self.rmap.items():
                    for rm in rmap.split(L1):
                        savemap.submit((rm, self.num_chunks, None))
                savemap.reduce()
        else:
            # store sequentially
            logging.info('Saving %d RateMap(s)', len(self.rmap))
            for rmap in self.rmap.values():
                for g in rmap.gdic:
                    _store(rmap.to_array(g), self.num_chunks, self.datastore)

        if oq.disagg_by_src:
            store_mean_rates_by_src(self.datastore, self.srcidx, acc)

    # NB: the largest mean_rates_by_src is SUPER-SENSITIVE to numerics!
    # in particular disaggregation/case_15 is sensitive to num_cores
    # with very different values between 2 and 16 cores(!)
    def check_mean_rates(self, mean_rates_by_src):
        """
        The sum of the mean_rates_by_src must correspond to the mean_rates
        """
        try:
            hcurves = self.datastore['hcurves-stats'][0, 0]
        except KeyError:  # if there are no ruptures close to the site
            return
        # NB: the mean_rates_by_src are annual rates, see get_rates
        exp = disagg.to_rates(hcurves) / self.oqparam.investigation_time
        got = mean_rates_by_src[0].sum(axis=2)  # sum over the sources
        for m in range(len(got)):
            # skipping large rates which can be wrong due to numerics
            # (it happens in logictree/case_05 and in Japan); the rates
            # are compared in the investigation time, where the poes
            # saturate (see to_rates)
            ok = got[m] * self.oqparam.investigation_time < 2.
            numpy.testing.assert_allclose(got[m, ok], exp[m, ok], atol=1E-5)

    def store_info(self):
        """
        Store full_lt, source_info and source_data
        """
        self.store_rlz_info(self.rel_ruptures)
        self.store_source_info(self.source_data)

        # check est_ctxs vs num_ctxs only for many sites
        if self.oqparam.hazard_calculation_id is None and (
                self.N > self.oqparam.max_sites_disagg):
            fields = ['source_id', 'grp_id', 'code', 'est_ctxs', 'num_ctxs']
            info = self.datastore['source_info'][:][fields]
            # NB: the estimates are computed on a sample of the sites (see
            # preclassical._get_srcfilter), so they are unreliable for the
            # sources with few contexts, like the ones reaching a single
            # site at the edge of the maximum distance; such sources are
            # negligible and are not checked
            info = info[info['num_ctxs'] > 1E-4 * info['num_ctxs'].sum()]
            bad = (info['est_ctxs'] < info['num_ctxs']) & (
                delta(info['est_ctxs'], info['num_ctxs']) > .5)
            if bad.any():
                logging.warning(
                    'The estimated number of contexts is way off\n' +
                    views.text_table(info[bad], ext='org'))

        # NB: the impact factor is the number of effective ruptures;
        # consider for instance a point source producing 200 ruptures
        # for points within the pointsource_distance (n points) and
        # producing 20 effective ruptures for the N-n points outside;
        # then impact = (200 * n + 20 * (N-n)) / N; for n=1 and N=10
        # it gives impact = 38, i.e. there are 38 effective ruptures
        df = pandas.DataFrame(self.source_data)
        df['impact'] = df.nctxs / self.N
        self.datastore.create_df('source_data', df)
        self.source_data.clear()  # save a bit of memory

    def collect_hazard(self, acc, pmap_by_kind):
        """
        Populate hcurves and hmaps in the .hazard dictionary

        :param acc: ignored
        :param pmap_by_kind: a dictionary of MapArrays
        """
        # this is practically instantaneous
        if pmap_by_kind is None:  # instead of a dict
            raise MemoryError('You ran out of memory!')
        for kind in pmap_by_kind:  # hmaps-XXX, hcurves-XXX
            pmaps = pmap_by_kind[kind]
            if kind in self.hazard:
                array = self.hazard[kind]
            else:
                shape, dtype = self.hazard_specs[kind]
                array = self.hazard[kind] = numpy.zeros(shape, dtype)
            for r, pmap in enumerate(pmaps):
                for idx, sid in enumerate(pmap.sids):
                    array[sid, r] = pmap.array[idx]  # shape (M, P)

    def post_execute(self, dummy):
        """
        Check for slow tasks
        """
        try:
            info = self.datastore.read_df('starmap_info', 'taskname')
        except hdf5.File.EmptyDataset:
            return
        # NB: the classical Starmap generates baseclassical subtasks when
        # the tasks are too slow, but their busy times are already summed
        # to the classical ones, so there is a single row per Starmap
        ser = info[info.index.isin([b'classical'])]
        # NB: with less than 4 seconds of busy time per worker the
        # efficiency is dominated by the startup of the workers and it is
        # meaningless, so the check is skipped (see eshm20)
        ser = ser[ser['maxtime'] >= 4]
        if not len(ser):
            return
        # NB: the check is meaningful only if there are enough tasks to
        # keep all the workers busy, since the busy times per worker
        # cannot be balanced with few tasks (i.e. a model with a single
        # source model logic tree branch and few sites, see the sslt test
        # in oq-risk-tests, with 2 tasks and 16 workers)
        ntasks = len(self.datastore['grp_keys'])
        if ntasks < 2 * parallel.num_cores:
            logging.info('Only %d tasks for %d workers, not checking for '
                         'slow tasks', ntasks, parallel.num_cores)
            return
        # NB: the efficiency of the *busy times* of the workers measures
        # how balanced the generated tasks are; since the tasks are built
        # from an estimate of the cost, and the estimate cannot be exact,
        # MIN_EFFICIENCY is considered acceptable (see the alaska and
        # sam_small tests in oq-risk-tests)
        slow_tasks = (ser['efficiency'] < self.MIN_EFFICIENCY).any()
        if slow_tasks and self.SLOW_TASK_ERROR:
            raise RuntimeError('Slow tasks in #%d' % self.datastore.calc_id)
        elif slow_tasks:
            logging.warning('There were slow tasks')

    def _create_hcurves_maps(self):
        N = len(self.sitecol)
        R = len(self.datastore['weights'])
        S, M, P, L1 = base.create_hcurves_maps(
            self.datastore, self.oqparam, N, R)
        self.M = M
        self.L1 = L1
        return N, S, M, P, L1

    # called by execute before post_execute
    def build_curves_maps(self):
        """
        Compute and store hcurves-rlzs, hcurves-stats, hmaps-rlzs, hmaps-stats
        """
        oq = self.oqparam
        hstats = oq.hazard_stats()
        N, S, M, P, L1 = self._create_hcurves_maps()
        if '_rates' in set(self.datastore) or not self.datastore.parent:
            dstore = self.datastore
        else:
            dstore = self.datastore.parent
        allargs = [(getter, hstats, oq.individual_rlzs, self.amplifier)
                   for getter in getters.map_getters(dstore, self.full_lt, oq)]
        if not allargs:  # case_60
            logging.warning('No rates were generated')
            return
        self.hazard = {}  # kind -> array
        hcbytes = 8 * N * S * M * L1
        hmbytes = 8 * N * S * M * P if oq.poes else 0
        if hcbytes:
            logging.info('Producing %s of hazard curves', humansize(hcbytes))
        if hmbytes:
            logging.info('Producing %s of hazard maps', humansize(hmbytes))
        kinds = ('hcurves-stats', 'hcurves-rlzs',
                 'hmaps-stats', 'hmaps-rlzs')
        self.hazard_specs = {
            kind: (self.datastore[kind].shape, self.datastore[kind].dtype)
            for kind in kinds if kind in self.datastore}
        # the datastore is read-only while the postclassical tasks run,
        # the writes are done explicitly after the Starmap
        with self.datastore.reopen('r'):
            if oq.fastmean:
                smap = parallel.Starmap(
                    fast_mean, [args[0:1] for args in allargs],
                    h5=self.datastore, perf='memory',
                )
            else:
                smap = parallel.Starmap(
                    postclassical, allargs,
                    h5=self.datastore, perf='memory',
                )
            smap.reduce(self.collect_hazard)
        with self.datastore.reopen('a'):
            for kind in sorted(self.hazard):
                logging.info('Saving %s', kind)  # very fast
                self.datastore[kind][:] = self.hazard.pop(kind)

        # Plotting and the stability check below both need mean outputs.
        if ('mean' in hstats and 'hmaps-stats' in self.datastore
                and not oq.tile_spec):
            with self.datastore.reopen('a'):
                self.plot_hmaps()

            # check numerical stability of the hmaps around the poes
            if self.N <= oq.max_sites_disagg and not self.amplifier:
                mean_hcurves = self.datastore.sel(
                    'hcurves-stats', stat='mean')[:, 0]
                check_hmaps(mean_hcurves, oq.imtls, oq.poes)

    def plot_hmaps(self):
        """
        Generate hazard map plots if there are more than 1000 sites
        """
        hmaps = self.datastore.sel('hmaps-stats', stat='mean')  # NSMP
        maxhaz = hmaps.max(axis=(0, 1, 3))
        mh = dict(zip(self.oqparam.imtls, maxhaz))
        logging.info('The maximum hazard map values are %s', mh)
        if Image is None or not self.from_engine:  # missing PIL
            return
        if self.N < 1000:  # few sites, don't plot
            return
        M, P = hmaps.shape[2:]
        logging.info('Saving %dx%d mean hazard maps', M, P)
        inv_time = self.oqparam.investigation_time
        allargs = []
        for m, imt in enumerate(self.oqparam.imtls):
            for p, poe in enumerate(self.oqparam.poes):
                dic = dict(m=m, p=p, imt=imt, poe=poe, inv_time=inv_time,
                           calc_id=self.datastore.calc_id,
                           array=hmaps[:, 0, m, p])
                allargs.append((dic, self.sitecol.lons, self.sitecol.lats))
        smap = parallel.Starmap(make_hmap_png, allargs, h5=self.datastore)
        for dic in smap:
            self.datastore['png/hmap_%(m)d_%(p)d' % dic] = dic['img']
