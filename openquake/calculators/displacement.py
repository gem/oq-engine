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
# OpenQuake is distributed in the hope that it will be useful, but
# WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU
# Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with OpenQuake. If not, see <http://www.gnu.org/licenses/>.

"""
Probabilistic Fault Displacement (PFD) calculator (``displacement`` mode).

Unlike the classical calculator there are no GSIMs: the ground-shaking
machinery is used only to build the rupture/site contexts (through the
no-op :class:`openquake.pfd.gsim.PFDGMPE`), while the annual exceedance
rates come from the FDHA kernel
:func:`openquake.hazardlib.calc.displacement.calc_rates`.  The PFD logic
tree is the ``extra_lt`` of the full logic tree, so the realizations are
``R = sm_rlzs * 1 * pfd_paths``.

As in the classical calculator the rates over the investigation time
(annual rate times ``investigation_time``) are stored sparsely in the
``_rates`` table (``sid, lid, gid, rate``), so that the hazard curves are
probabilities of exceedance in the investigation time and the hazard maps
refer to the ``poes`` in that time; ``mean_rates_by_src`` keeps the annual
rates.  The hazard curves are recomputed from the table with
:class:`openquake.calculators.getters.MapGetter`; here the ``gid`` is the
full realization ordinal (``trt_rlzs = [[r] for r in range(R)]``), since
the varying dimension is the extra (PFD) realization, not a GSIM one.
``hcurves-rlzs`` is stored only when ``R == 1`` or ``individual_rlzs``.
"""
import itertools
import logging
import operator
import time
import numpy
import pandas

from openquake.baselib import parallel, hdf5
from openquake.baselib.general import humansize, block_splitter
from openquake.hazardlib import valid, source_reader, InvalidFile, get_smlt
from openquake.hazardlib.tom import NegativeBinomialTOM
from openquake.hazardlib.calc.displacement import (
    calc_rates, get_lower_depth, DEFAULT_RED_CFG, FLOATING_CODES,
    SurfaceRuptures)
from openquake.hazardlib.map_array import (
    MapArray, compute_hazard_maps, rates_dt)
from openquake.hazardlib.pfd_lt import (
    CALC_R_SIGMA_SLOT, R_SIGMA_KM_KEY, PFD_SLOTS_BY_UTYPE, logical_id,
    source_basename)
from openquake.pfd.adapter import PFDModelAdapter, style_from_rake
from openquake.pfd.meta import canonical
from openquake.pfd.registry import get_available
from openquake.pfd.visini import VisiniSecondaryCalculator
from openquake.calculators import base
from openquake.calculators.classical import _store
from openquake.hazardlib.calc.disagg import to_probs
from openquake.calculators.getters import MapGetter, slice_dt

F32 = numpy.float32
F64 = numpy.float64
U32 = numpy.uint32
# where q is 1 (a certain exceedance, or a model that rounds 1 - q to 0 at
# very small displacements, as Petersen et al., 2011, does at 0.1 mm where
# 1 - q is 3.7e-18) only p(0) is left, and the rate is -log max(p(0), 1e-45),
# finite: an infinite rate makes the std curve NaN and lets a realization of
# any weight make the mean certain. Where the rate at the largest q below 1
# is larger (three or more certain occurrences), that rate is used, so that
# the rate never decreases as q grows. Both are approximations: a rounded q
# has lost 1 - q
LOG_MIN_PNE = numpy.log(1E-45)
Q_MAX = numpy.nextafter(1., 0.)  # the largest q below 1
GZIP = 'gzip'
get_weight = operator.attrgetter('weight')


def get_adapters(selections, r_sigma, near_far_threshold_km=0.2):
    """
    Build the PFD model adapters for one realization.

    The adapters are needed because the ~60 ported FDHA models do not
    share a calling convention: ``get_prob`` takes different arguments
    depending on the model (``d``/``mag``/``r``/``rx``/``X_L_ratio``/
    ``pixel_size``/``version``/``percentile``/``vs30``/...), sometimes
    returns Monte-Carlo samples or a different array orientation, and
    some declare a near-field floor or a multi-fault reference line.
    :class:`~openquake.pfd.adapter.PFDModelAdapter` hides all of this
    behind the fixed ``compute_primary_sr``/``compute_primary_fd``/
    ``compute_secondary_sr``/``compute_secondary_fd`` interface used by
    the rate kernel, so the models can stay paper-faithful.  It is
    scheduled for removal once the models expose a common vectorized
    ``compute(ctx)`` interface (EngineIntegration.md sections 4.2 and 8).

    :param selections: slot -> PfdModelChoice for one realization
    :param r_sigma: the scalar ``r_sigma_km`` (used when not overridden)
    :param near_far_threshold_km: the Visini near/far regime threshold
    :returns: ``(adapters_by_model_type, r_sigma_km)``
    """
    adapters = {}
    for slot, choice in selections.items():
        if slot == CALC_R_SIGMA_SLOT:
            r_sigma = choice.params[R_SIGMA_KM_KEY]
            continue
        cls = get_available(slot)[choice.class_name]
        adapter = PFDModelAdapter(cls(**choice.params), choice.params)
        adapters[adapter.model_type] = adapter
    # the Visini models need the combined secondary pipeline instead of the
    # generic P(SR) x P(FD) product (they sum the A/B/C combinations)
    sr = adapters.get('secondary_sr')
    fd = adapters.get('secondary_fd')
    pipeline = 'generic'
    for adapter in (sr, fd):
        if adapter is not None:
            pipeline = getattr(adapter.model, 'SECONDARY_PIPELINE', 'generic')
            if pipeline != 'generic':
                break
    if sr is not None and fd is not None and pipeline == 'visini':
        case = (fd.model_params.get('case')
                or sr.model_params.get('case') or 'case1')
        adapters['secondary_combined'] = VisiniSecondaryCalculator(
            sr.model, fd.model, case_label=case,
            pixel_size=sr.model_params.get('pixel_size', 100),
            near_far_threshold_km=near_far_threshold_km,
            # the branch's own Rank-2 sampling (e.g. "legacy" for the
            # published Fig. 13 example), not the pipeline default
            segment_sampling=sr.model.segment_sampling or 'truncated')
    return adapters, r_sigma


def pfd_methods(pfd_lt):
    """
    :param pfd_lt: a :class:`~openquake.hazardlib.pfd_lt.PFDLogicTree`
    :returns: the union of ``MULTIFAULT_REFERENCE_LINE`` methods declared by
        the PFD models in the logic tree (the FDHA analogue of collecting
        the union of the GMPEs' ``REQUIRES_DISTANCES``)
    """
    # Raw sections are always available and are the safe default.  Only an
    # explicit model declaration requests an expensive smoothed line. ECS/LCP
    # can consume substantial CPU and memory, especially for long traces; the
    # base-class default must not turn every rupture into an LCP calculation.
    methods = {'segments'}
    for branchset in pfd_lt.branchsets:
        slot = PFD_SLOTS_BY_UTYPE.get(branchset.uncertainty_type)
        if slot is None:
            continue
        available = get_available(slot)
        for branch in branchset.branches:
            if not isinstance(branch.value, tuple):
                continue  # dummy/pseudo branch
            cls = available.get(branch.value[0])
            if cls is not None:
                # a deprecated name inherits the declaration of its model
                method = canonical(cls).__dict__.get(
                    'MULTIFAULT_REFERENCE_LINE')
                if method is not None:
                    methods.add(method)
    return methods


def pinned_geometry(pfd_lt):
    """
    :param pfd_lt: a :class:`~openquake.hazardlib.pfd_lt.PFDLogicTree`
    :returns: a list of triples ``(branch_id, class_name, params)`` for the
        primary surface-rupture branches that pin a parameter describing
        the geometry of the fault (the dip or the seismogenic depth of
        Mammarella et al. 2024), which otherwise comes from each source
    """
    out = []
    available = get_available('primary_surf_rup')
    for branchset in pfd_lt.branchsets:
        slot = PFD_SLOTS_BY_UTYPE.get(branchset.uncertainty_type)
        if slot != 'primary_surf_rup':
            continue
        for branch in branchset.branches:
            if not isinstance(branch.value, tuple):
                continue  # dummy/pseudo branch
            class_name, params = branch.value
            cls = available.get(class_name)
            if cls is None:
                continue
            pinned = PFDModelAdapter(
                cls(**params), params).pinned_geometry_params()
            if pinned:
                out.append((branch.branch_id, class_name, pinned))
    return out


def set_pfd_methods(cmakers, methods):
    """
    Attach the multi-fault reference-line union to the cmakers and add the
    matching context fields (one ``(r, x_L, L)`` set per non-'segments'
    method; 'segments' reuses the canonical ``rtor``/``x_l``/``length``).
    """
    extra = set()
    for method in methods:
        if method != 'segments':
            extra.update((f'rtor_{method}', f'x_l_{method}',
                          f'length_{method}'))
    for cmaker in cmakers:
        cmaker.pfd_methods = methods
        for name in extra:
            cmaker.defaultdict[name] = F64(0.)


def _mags(mags):
    # compact magnitude list for the log, i.e. "5.05, 5.15, ... (12 values)"
    mags = sorted(mags)
    if len(mags) > 4:
        return '%s, %s, ..., %s (%d values)' % (
            mags[0], mags[1], mags[-1], len(mags))
    return ', '.join(map(str, mags))


def check_apply_to_sources(pfd_lt, source_model_lt, oq):
    """
    Check that the applyToSources filters of the PFD logic tree name sources
    of the source models, as the source model logic tree requires for its
    own filters
    """
    if oq.source_id:
        # the source model logic tree has been reduced to the selected
        # sources, while the filters can name the others
        source_model_lt = get_smlt(vars(oq))
    source_data = getattr(source_model_lt, 'source_data', ())
    known = set(source_data['source']) if len(source_data) else set()
    if not known:  # no information on the sources
        return
    for bset in pfd_lt.branchsets:
        for src_id in bset.filters.get('applyToSources') or ():
            if src_id in known:
                continue
            msg = ('%s: applyToSources="%s": there is no such source in the '
                   'source models' % (pfd_lt.filename, src_id))
            if logical_id(src_id) in known:
                msg += ('; by the colon convention "%s" is a fragment of the '
                        'source "%s", which the logic trees refer to' % (
                            src_id, logical_id(src_id)))
            raise InvalidFile(msg)


def check_independent(csm):
    """
    Raise an error for groups of mutually exclusive sources or ruptures and
    for clusters of sources, whose weights and occurrence rate the
    calculator does not use: it adds the rates of all the sources and
    ruptures as independent
    """
    for src_group in csm.src_groups:
        if getattr(src_group, 'cluster', False):
            raise InvalidFile(
                'The source group %s is a cluster of sources: clusters are '
                'not supported by the displacement calculator' %
                src_group.name)
        for attr in ('src_interdep', 'rup_interdep'):
            if getattr(src_group, attr, 'indep') == 'mutex':
                raise InvalidFile(
                    'The source group %s has %s="mutex": mutually exclusive '
                    'sources and ruptures are not supported by the '
                    'displacement calculator' % (src_group.name, attr))


def check_inferred_rates(csm):
    """
    Raise an error if a rate is to be inferred (infer_occur_rates = true)
    from a probability of no occurrence equal to 0, i.e. an infinite rate
    """
    for src_group in csm.src_groups:
        for src in src_group:
            if getattr(src, 'infer_occur_rates', False):
                p0 = numpy.array([probs[0] for probs in src.probs_occur])
                if (p0 <= 0.).any():
                    raise ValueError(
                        'Source %s: a rupture has probability 0 of no '
                        'occurrence, so no rate can be inferred from it; '
                        'set infer_occur_rates = false to use its '
                        'probabilities of occurrence' % src.source_id)


def get_stat_curve(rates, weights, stat):
    """
    :param rates: rates over the investigation time, shape (L, R)
    :param weights: weights of the realizations, shape R
    :param stat: a function of (values, weights), see OqParam.hazard_stats
    :returns: the statistical curve, as probabilities in the investigation
        time: the statistic is taken on the rates themselves, since rates
        recomputed from probabilities saturate where a probability rounds
        to 1 (long investigation times)
    """
    return to_probs(stat(rates.T, weights))


def get_surface_ctxs(src, cmaker, sitecol, tolerance):
    """
    :param tolerance: surface_rupture_depth_tolerance_km
    :returns: the contexts of the ruptures of the source with the top edge
        at the surface (within `tolerance`), with ``zbot`` set to the
        declared lower seismogenic depth of the source, if any
    """
    if src.code in FLOATING_CODES:
        # the down-dip float gives the geometry, not a probability:
        # the surface positions carry the whole rate of their magnitude
        # and P(SR | m) comes from the primary surface-rupture model only
        surf = SurfaceRuptures(src, tolerance)
        ctxs = list(cmaker.get_ctxs(surf, sitecol))
        # a collapsed rupture stands for all the down-dip positions,
        # so its bottom is the bottom of the source
        lower_depth = surf.lower_depth
        if surf.blind:
            logging.warning(
                'Source %s: the ruptures of magnitude %s have positions '
                'along strike where no top edge is within '
                'surface_rupture_depth_tolerance_km=%s of the surface; '
                'there they are treated as blind and give no displacement '
                'hazard (annual rate %.3e discarded)',
                src.source_id, _mags(surf.blind), tolerance,
                sum(surf.blind.values()))
    else:
        # the ruptures are given one by one (no float): a rupture with
        # a buried top edge is a blind rupture by construction
        ctxs = [ctx for ctx in cmaker.get_ctxs(src, sitecol)
                if float(numpy.asarray(ctx.ztor).flat[0]) <= tolerance]
        # the declared depth of a characteristic fault, if any
        lower_depth = get_lower_depth(src)
    for ctx in ctxs:
        if lower_depth is not None:
            # the seismogenic depth seen by the surface-rupture models is
            # the declared one, not the bottom of the rupture mesh
            ctx.zbot[:] = lower_depth
        if getattr(src, 'infer_occur_rates', False):
            # the probabilities of occurrence of a multi-fault source refer
            # to the investigation time (see SourceConverter), so the rate
            # inferred from them, -log(P0), is the rate over that time
            ctx.occurrence_rate /= cmaker.investigation_time
    return ctxs


def explicit_rates(probs, q):
    """
    :param probs: probabilities of 0, 1, 2... occurrences of a rupture in
        the investigation time
    :param q: probabilities that one occurrence exceeds the levels
    :returns: -log P(no exceedance) in the investigation time, as in
        tom.get_pnes, with the probabilities normalized (they may have been
        stored in single precision). Where the probability of exceedance,
        sum_k p(k) (1 - (1 - q)^k), is small it is computed directly, so
        that the result is exactly 0 where q = 0; elsewhere log P(no
        exceedance) = log sum_k p(k) (1 - q)^k is computed in log space,
        exact however small. Where q is 1 the rate is finite (see
        LOG_MIN_PNE)
    """
    with numpy.errstate(under='ignore'):  # the far tail underflows
        probs = numpy.asarray(probs, float)
        probs = probs / probs.sum()
        # log(1 - q), with q = 1 taken as the largest q below 1
        log_q0 = numpy.log1p(-numpy.minimum(q, Q_MAX))
        with numpy.errstate(divide='ignore'):  # log(0) = -inf, intended
            log_p0 = numpy.log(probs[0])
        log_pne = numpy.full_like(q, log_p0)
        poe = numpy.zeros_like(q)
        poe1 = 0.  # the probability of exceedance where q = 1
        for k in numpy.flatnonzero(probs[1:]) + 1:  # no zero-mass terms
            poe -= probs[k] * numpy.expm1(k * log_q0)
            poe1 += probs[k]
            log_pne = numpy.logaddexp(
                log_pne, numpy.log(probs[k]) + k * log_q0)
        rates = numpy.where(
            poe < .5, -numpy.log1p(-numpy.minimum(poe, .5)), -log_pne)
        # q = 1 as before, unless the rate at the largest q below 1 is larger
        rate1 = (-numpy.log1p(-poe1) if poe1 < .5
                 else -max(log_p0, LOG_MIN_PNE))
        return numpy.where(q >= 1, numpy.maximum(rates, rate1), rates)


def has_probs(ctx):
    """
    :returns: True if the rupture of the context comes with the
        probabilities of 0, 1, 2... occurrences in the investigation time,
        which are then used instead of its rate (as in tom.get_pnes)
    """
    return numpy.shape(ctx.probs_occur)[-1] > 0


def get_rates(ctxs, n_sites, adapters, levels, oq, r_sigma, tom=None):
    """
    :param ctxs: contexts of the ruptures of one source at the surface
    :param levels: displacement levels of one IMT
    :param tom: the temporal occurrence model of the source
    :returns: the rates of exceedance over the investigation time, shape
        (n_sites, len(levels))
    """
    itime = oq.investigation_time
    poisson = [ctx for ctx in ctxs if not has_probs(ctx)]
    rates = numpy.zeros((n_sites, len(levels)))
    if poisson:
        rate, _principal, _distributed = calc_rates(
            poisson, n_sites, adapters, levels, oq.r_threshold_km, r_sigma,
            DEFAULT_RED_CFG)
        rates += rate * itime
    for ctx in ctxs:
        if not has_probs(ctx):
            continue
        # a rupture given with the probabilities of 0, 1, 2... occurrences
        # in the investigation time (multi-fault source with
        # infer_occur_rates = false, non-parametric source, negative
        # binomial TOM, which also has a finite rate): as in the
        # classical calculator, -log P(no exceedance), where P(no
        # exceedance) = sum_k p(k) (1 - q)^k and q is the probability that
        # one occurrence exceeds the level
        rate = ctx.occurrence_rate.copy()
        ctx.occurrence_rate[:] = 1.
        try:
            q, _principal, _distributed = calc_rates(
                [ctx], n_sites, adapters, levels, oq.r_threshold_km, r_sigma,
                DEFAULT_RED_CFG)
        finally:
            ctx.occurrence_rate[:] = rate
        sids = numpy.unique(ctx.sids)
        q = q[sids].clip(0., 1.)
        if isinstance(tom, NegativeBinomialTOM):
            # probs_occur is the distribution truncated at 10 occurrences;
            # the probability generating function of the negative binomial
            # gives P(no exceedance) = (1 + alpha * rate * T * q) **
            # (-1 / alpha) exactly, with the parameters of the TOM
            rates[sids] += numpy.log1p(
                tom.alpha * rate[0] * tom.time_span * q) / tom.alpha
            continue
        rates[sids] += explicit_rates(ctx.probs_occur[0], q)
    return rates


def displacement(srcs, cmaker, sitecol, pfd_lt, rlzs_by_ts, bset_values,
                 monitor):
    """
    Compute the displacement rates of a block of sources for the active
    realizations of the source group.

    :param srcs: a block of sources of the same group, built *without*
        the uncertainties of the source model logic tree
    :param rlzs_by_ts: a dictionary trt_smrs -> list of
        :class:`~openquake.hazardlib.logictree.LtRealization` objects, one
        entry per set of realizations with the same uncertainties
    :param bset_values: the uncertainties to apply to the sources, as
        returned by :func:`~openquake.hazardlib.source_reader.
        prepare_bset_values`
    :returns: ``(rmap, src_rates)`` where ``rmap`` is a rates
        :class:`~openquake.hazardlib.map_array.MapArray` with ``gids`` set
        to the realization ordinals, and ``src_rates`` maps source
        basename to the mean over the realizations, shape ``(N, M, L1)``
    """
    cmaker.init_monitoring(monitor)
    oq = cmaker.oq
    itime = oq.investigation_time
    N = len(sitecol)
    imts = list(cmaker.imtls)
    imls = [cmaker.imtls[imt] for imt in imts]
    M, L1 = len(imts), cmaker.imtls.size // len(imts)
    L = M * L1
    gids = U32(sorted({rlz.ordinal for rlzs in rlzs_by_ts.values()
                       for rlz in rlzs}))
    col = {gid: k for k, gid in enumerate(gids)}
    rmap = MapArray(sitecol.sids, L, len(gids), rates=True).fill(0.)
    rmap.gids = gids
    src_rates = {}
    source_data = {k: [] for k in (
        'src_id', 'grp_id', 'nctxs', 'nrupts', 'weight', 'ctimes', 'taskno')}
    task_no = getattr(monitor, 'task_no', 0)
    tolerance = oq.surface_rupture_depth_tolerance_km
    # the uncertainties of the source model logic tree (MFD, geometry...)
    # are applied here, one set of realizations at a time
    modified = [(rlzs_by_ts[trt_smrs], src)
                for trt_smrs, grp in source_reader.modified_groups(
                    srcs, bset_values)
                for src in grp]
    for rlzs, src in modified:
        t0 = time.time()
        basename = valid.basename(src)
        # the ID of the source in the logic trees, for applyToSources
        srcid = logical_id(src.source_id)
        ctxs = get_surface_ctxs(src, cmaker, sitecol, tolerance)
        # the faulting style of each rupture, from its own rake (the
        # ruptures of a multi-fault source have different rakes)
        by_style = {}
        for ctx in ctxs:
            by_style.setdefault(style_from_rake(ctx.rake[0]), []).append(ctx)
        if ctxs:
            # the key of mean_rates_by_src, as in csm.get_basenames()
            src_rate = src_rates.setdefault(
                source_basename(src.source_id), numpy.zeros((N, M, L1), F64))
            tom = getattr(src, 'temporal_occurrence_model', None)
            for rlz, (style, sctxs) in itertools.product(
                    rlzs, by_style.items()):
                k = col[rlz.ordinal]
                selections = pfd_lt.selections_for(
                    rlz.extra_rlz.lt_path, srcid, style)
                adapters, r_sigma = get_adapters(
                    selections, oq.r_sigma_km, oq.near_far_threshold_km)
                for m, levels in enumerate(imls):
                    # as in the classical calculator the _rates table
                    # holds the rates over the investigation time, so
                    # that the curves are probabilities of exceedance
                    # in that time; mean_rates_by_src stays annual
                    rate = get_rates(sctxs, N, adapters, levels, oq, r_sigma,
                                     tom)
                    rmap.array[:, m*L1:(m+1)*L1, k] += rate
                    src_rate[:, m, :] += rlz.weight[-1] * rate / itime
        source_data['src_id'].append(basename)
        source_data['grp_id'].append(src.grp_id)
        source_data['nctxs'].append(sum(len(ctx) for ctx in ctxs))
        source_data['nrupts'].append(src.num_ruptures)
        source_data['weight'].append(src.weight)
        source_data['ctimes'].append(time.time() - t0)
        source_data['taskno'].append(task_no)
    return rmap, src_rates, source_data


@base.calculators.add('displacement')
class DisplacementCalculator(base.HazardCalculator):
    """
    Calculator for the ``displacement`` calculation mode.
    """
    def agg(self, acc, result):
        if result is None:
            raise MemoryError('You ran out of memory!')
        rmap, src_rates, source_data = result
        rates = rmap.to_array(rmap.gids)
        if len(rates):
            _store(rates, 1, self.datastore.hdf5)
        for key, value in src_rates.items():
            if key in acc['src_rates']:
                acc['src_rates'][key] += value
            else:
                acc['src_rates'][key] = value
        for key, values in source_data.items():
            acc['source_data'].setdefault(key, []).extend(values)
        return acc

    def execute(self):
        oq = self.oqparam
        N = len(self.sitecol)
        self.store_rlz_info({})
        # create source_info before the tasks, so store_source_info will
        # update the actual number of contexts (not the estimated one)
        source_reader.create_source_info(self.csm, self.datastore.hdf5)
        # multiFaultSource sections need their .msparams before iter_ruptures
        self.csm.set_msparams()
        rlzs = self.full_lt.get_realizations()
        pfd_lt = self.full_lt.extra_lt
        check_apply_to_sources(pfd_lt, self.full_lt.source_model_lt, oq)
        check_inferred_rates(self.csm)
        check_independent(self.csm)
        cmakers = self.csm.get_cmakers()
        for cmaker in cmakers:
            # one rupture per context: the task reads the rake, rate and
            # probabilities of occurrence of a context from its first row
            cmaker.collapse_precision = 0
        # only the reference-line methods the PFD models actually declare
        set_pfd_methods(cmakers, pfd_methods(pfd_lt))
        for branch_id, class_name, pinned in pinned_geometry(pfd_lt):
            logging.warning(
                'PFD branch %s: %s is evaluated with %s for every source, '
                'instead of the dip and lower seismogenic depth of each '
                'source; remove the parameter(s) from the branch to use '
                'the geometry of the sources', branch_id, class_name,
                ', '.join('%s=%s' % kv for kv in pinned.items()))
        # the sparse table from which the curves are recomputed
        self.datastore.create_df(
            '_rates', [(n, rates_dt[n]) for n in rates_dt.names], GZIP)
        self.datastore.create_dset('_rates/slice_by_idx', slice_dt)
        allargs = []
        # cmakers holds one ContextMaker per *unique* trt_smrs: map each
        # group through cmakers.inverse, as ContextMakerSequence.enumerate
        # does, not by position
        for (grp_id, cmaker), src_group in zip(
                cmakers.enumerate(), self.csm.src_groups):
            sources = list(src_group)
            maxw = sum(s.weight for s in sources) / (
                oq.concurrent_tasks or 1)
            for block in block_splitter(
                    sources, maxw, get_weight, sort=True):
                # one entry per set of realizations sharing the same
                # uncertainties, with the realizations of the set
                rlzs_by_ts = {}
                for src in block:
                    for trt_smrs in src.get_ts_sets():
                        if trt_smrs not in rlzs_by_ts:
                            [active] = self.full_lt.get_rlzs_by_gsim(
                                trt_smrs).values()
                            rlzs_by_ts[trt_smrs] = [rlzs[r] for r in active]
                allargs.append((
                    block, cmaker, self.sitecol, pfd_lt, rlzs_by_ts,
                    source_reader.prepare_bset_values(self.full_lt, block)))
        logging.info('Sending {:_d} tasks'.format(len(allargs)))
        # Multifault workers read sections while the parent writes _rates.
        self.datastore.swmr_on()
        smap = parallel.Starmap(displacement, allargs, h5=self.datastore)
        acc = smap.reduce(self.agg, {'src_rates': {}, 'source_data': {}})
        # the readers are done: back to the ordinary mode before creating
        # the output datasets, which SWMR does not allow
        self.datastore.close()
        self.datastore.open('a')
        self.store_source_info(acc['source_data'])
        df = pandas.DataFrame(acc['source_data'])
        df['impact'] = df.nctxs / N
        self.datastore.create_df('source_data', df)
        return acc['src_rates']

    def _store_mean_rates_by_src(self):
        M = len(self.oqparam.imtls)
        L1 = self.oqparam.imtls.size // M
        dic = dict(shape_descr=['site_id', 'imt', 'lvl', 'src_id'],
                   site_id=len(self.sitecol), imt=list(self.oqparam.imtls),
                   lvl=L1, src_id=numpy.array(self.basenames))
        arr = numpy.zeros((len(self.sitecol), M, L1, len(self.basenames)), F32)
        for b, s in enumerate(self.basenames):
            arr[:, :, :, b] = self.src_rates.get(
                s, numpy.zeros((len(self.sitecol), M, L1), F64))
        self.datastore['mean_rates_by_src'] = hdf5.ArrayWrapper(arr, dic)

    def post_execute(self, src_rates):
        oq = self.oqparam
        self.src_rates = src_rates
        self.basenames = self.csm.get_basenames()
        N = len(self.sitecol)
        R = self.full_lt.get_num_paths()
        imts = list(oq.imtls)
        # create the hcurves-*/hmaps-* datasets (shared with classical)
        S, M, P, L1 = base.create_hcurves_maps(
            self.datastore, oq, N, R)
        store_rlzs = R == 1 or oq.individual_rlzs
        sids = self.sitecol.sids
        # the varying dimension is the extra (PFD) realization, so gid=rlz
        trt_rlzs = [U32([r]) for r in range(R)]
        # Unlike the classical calculator, which splits the sites in
        # chunks via get_num_chunks/MapGetter tiles, here we read the whole
        # _rates table with a single MapGetter (chunk 0).  This is simpler
        # and fine for the current use cases; for very large N x R it would
        # materialize the full (N, L, R) array in memory.
        getter = MapGetter([self.datastore.filename], 0, trt_rlzs, sids, R, oq)
        # in double precision, as in the classical calculator: the float32
        # copy in the datastore moves the knots of the quantiles
        weights = numpy.array(
            [rlz.weight[-1] for rlz in self.full_lt.get_realizations()])
        hstats = oq.hazard_stats()
        if store_rlzs:
            hcurves_rlzs = numpy.zeros((N, R, M, L1), F32)
            if P:
                hmaps_rlzs = numpy.zeros((N, R, M, P), F32)
        if S:
            hcurves_stats = numpy.zeros((N, S, M, L1), F32)
            if P:
                hmaps_stats = numpy.zeros((N, S, M, P), F32)
        # rates over the investigation time; since gid == rlz the third
        # axis of the array is the realization axis
        array = getter.init()
        for idx, sid in enumerate(sids):
            rates = array[getter.sid2idx[sid]].astype(F64)  # shape (L, R)
            hcurve = to_probs(rates)  # probabilities in the investigation time
            if store_rlzs:
                for r in range(R):
                    hcurves_rlzs[idx, r] = hcurve[:, r].reshape(M, L1)
                    if P:
                        for m, imt in enumerate(imts):
                            slc = oq.imtls(imt)
                            hmaps_rlzs[idx, r, m] = compute_hazard_maps(
                                hcurve[slc, r].reshape(1, L1),
                                oq.imtls[imt], oq.poes)
            for s, stat in enumerate(hstats.values()):
                arr = get_stat_curve(rates, weights, stat)
                hcurves_stats[idx, s] = arr.reshape(M, L1)
                if P:
                    for m, imt in enumerate(imts):
                        slc = oq.imtls(imt)
                        hmaps_stats[idx, s, m] = compute_hazard_maps(
                            arr[slc].reshape(1, L1), oq.imtls[imt], oq.poes)
        if store_rlzs:
            self.datastore['hcurves-rlzs'][:] = hcurves_rlzs
            if P:
                self.datastore['hmaps-rlzs'][:] = hmaps_rlzs
        if S:
            self.datastore['hcurves-stats'][:] = hcurves_stats
            if P:
                self.datastore['hmaps-stats'][:] = hmaps_stats
        self._store_mean_rates_by_src()
        logging.info('Stored %s of hazard curves',
                     humansize(self.datastore['hcurves-stats'].nbytes))
