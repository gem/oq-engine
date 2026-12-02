# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2018-2026 GEM Foundation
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
# along with OpenQuake.  If not, see <http://www.gnu.org/licenses/>.

import copy
import math
import time
import logging
import warnings
import operator
import numpy
import shapely
from numba.typed import List
from scipy.interpolate import interp1d

from openquake.baselib import config
from openquake.baselib.general import (
    DictArray, RecordBuilder, split_in_slices, block_splitter,
    getsizeof)
from openquake.baselib.performance import Monitor, split_array, compile
from openquake.hazardlib import valid, imt as imt_module
from openquake.hazardlib.const import IMC, StdDev, KNOWN_DISTANCES
from openquake.hazardlib import imc_conversion
from openquake.hazardlib.tom import NegativeBinomialTOM, PoissonTOM
from openquake.hazardlib.stats import ndtr, get_tmax, _truncnorm_sf_cubic
from openquake.hazardlib.site import SiteCollection, site_param_dt
from openquake.hazardlib.calc.filters import (
    SourceFilter, IntegrationDistance, magdepdist,
    get_dparam, get_distances, getdefault, MINMAG, MAXMAG)
from openquake.hazardlib.map_array import MapArray
from openquake.hazardlib.source import rupture
from openquake.hazardlib.source.simple_fault import mesh_factor
from openquake.hazardlib.geo import multiline
from openquake.hazardlib.geo.mesh import Mesh
from openquake.hazardlib.geo.surface.planar import (
    project, project_back, get_distances_planar)
from openquake.hazardlib.gsim.nshmp_2014 import nga_west2_epistemic_adjustment
from openquake.hazardlib.gsim.backbone import (
    adjustment_options, run_adjustment)
from openquake.hazardlib.site_amplification import get_poes_site

U8 = numpy.uint8
I32 = numpy.int32
U32 = numpy.uint32
F16 = numpy.float16
F32 = numpy.float32
F64 = numpy.float64
TWO20 = 2**20
TWO16 = 2**16
TWO24 = 2**24
TWO32 = 2**32
STD_TYPES = (StdDev.TOTAL, StdDev.INTER_EVENT, StdDev.INTRA_EVENT)
MEA = 0
STD = 1
EPS = 1E-3

#: How many (rupture, site) pairs are as expensive as a single surviving
#: context, i.e. how much a discarded pair costs with respect to a context
#: on which the GSIMs are actually evaluated. Determined heuristically
#: from the @slowtask in oq-risk-tests
PAIR_COST = 20.
MAX_CTX = 10_000  # max number of rows passed to the GMPEs, see _gen_poes
# rows per slice in _gen_chunk_poes: the PoEs of a slice stay in the CPU
# cache, while the overhead per slice is small (128 or 256 are optimal)
SLICE_ROWS = 128
# max number of (expected) contexts held in memory at the same time when
# collapsing, see _collapse_by_mag; 5 millions gave workers of over 11 GB
# in the CHN model
COLLAPSE_PAIRS = 2_000_000
# REQUIRES_DISTANCES names that mean "give me closest-point coordinates";
# all three populate both ctx.clon and ctx.clat
CLOSEST_KEYS = frozenset({'clon', 'clat', 'clon_clat'})
bymag = operator.attrgetter('mag')

# These coordinates were provided by M Gerstenberger (personal
# communication, 10 August 2018)
cshm_polygon = shapely.geometry.Polygon([(171.6, -43.3), (173.2, -43.3),
                                         (173.2, -43.9), (171.6, -43.9)])


def _get(surfaces, param, dparam, mask=slice(None)):
    arr = numpy.array([dparam[sec.idx, param][mask] for sec in surfaces])
    return arr  # shape (S, N, ...)


def _get_tu(rup, dparam, mask):
    tor = rup.surface.tor
    arr = _get(rup.surface.surfaces, 'tuw', dparam, mask)
    S, N = arr.shape[:2]
    # keep the flipped values and then reorder the surface indices
    # arr has shape (S, N, 2, 3) where 2 refer to the flipping
    tuw = numpy.zeros((S, N, 3), F32)
    for s in range(S):
        idx = tor.soidx[s]
        flip = int(tor.flipped[idx])
        tuw[s] = arr[idx, :, flip, :]  # shape (N, 3)
    return multiline.get_tu(tor.shift, tuw)


def set_distances(ctx, rup, r_sites, param, dparam, mask, tu):
    """
    Set the distance attributes on the context; also manages paired
    attributes like clon_lat and rx_ry0.
    """
    if not dparam:
        # no multifault
        dists = get_distances(rup, r_sites, param)
        if param in ('clon_clat', 'rx_ry0'):
            p0, p1 = param.split('_')  # paired attributes
            setattr(ctx, p0, dists[:, 0])
            setattr(ctx, p1, dists[:, 1])
        else:
            setattr(ctx, param, dists)
    else:
        # use the MultiLine object
        u_max = rup.surface.msparam['u_max']
        if param in ('rx', 'ry0'):
            tut, uut = tu
            '''
            # sanity check with the right parameters t, u
            t, u = rup.surface.tor.get_tu(r_sites)
            numpy.testing.assert_allclose(tut, t)
            numpy.testing.assert_allclose(uut, u)
            '''
            if param == 'rx':
                ctx.rx = tut
            elif param == 'ry0':
                neg = uut < 0
                ctx.ry0[neg] = numpy.abs(uut[neg])
                big = uut > u_max
                ctx.ry0[big] = uut[big] - u_max
        elif param == 'rjb':
            rjbs = _get(rup.surface.surfaces, 'rjb', dparam, mask)
            ctx['rjb'] = numpy.min(rjbs, axis=0)
            '''
            # sanity check with the right rjb
            rjb = rup.surface.get_joyner_boore_distance(r_sites)
            numpy.testing.assert_allclose(ctx.rjb, rjb)
            '''
        elif param == 'clon_clat':
            coos = _get(rup.surface.surfaces, 'clon_clat', dparam, mask)
            # shape (numsections, numsites, 3)
            m = Mesh(coos[:, :, 0], coos[:, :, 1]).get_closest_points(r_sites)
            # shape (numsites, 3)
            ctx['clon'] = m.lons
            ctx['clat'] = m.lats
        elif param in ('rtor', 'x_l'):
            # PFD metrics are not in msparam: use the surface methods, which
            # for a MultiSurface implement the 'segments' semantics
            setattr(ctx, param, get_distances(rup, r_sites, param))


def concat(ctxs):
    """
    Concatenate context arrays
    """
    if not ctxs:
        return []
    ctx = ctxs[0]
    # if ctx has probs_occur, it is assumed to be non-poissonian
    if hasattr(ctx, 'probs_occur') and ctx.probs_occur.shape[1] >= 1:
        # case 27, 29, 62, 65, 75, 78, 80
        [shp] = list(set(ctx.probs_occur.shape[1] for ctx in ctxs))
        p_array = [p for p in ctxs if p.probs_occur.shape[1] == shp]
        out = numpy.concatenate(p_array).view(numpy.recarray)
    else:
        out = numpy.concatenate(ctxs).view(numpy.recarray)
    return out


def size(imtls):
    """
    :returns: size of the dictionary of arrays imtls
    """
    imls = imtls[next(iter(imtls))]
    return len(imls) * len(imtls)


def trivial(ctx, name):
    """
    :param ctx: a recarray
    :param name: name of a parameter
    :returns: True if the parameter is missing or single valued
    """
    if name not in ctx.dtype.names:
        return True
    return len(numpy.unique(numpy.float32(ctx[name]))) == 1


class Oq(object):
    """
    A mock for OqParam
    """
    af = None
    impact = False
    total_residual_correlation_model = None
    correlation_strategy = 'cholesky_decomposition'
    mea_tau_phi = False
    split_sources = True
    keep_rupdata = True
    use_rates = False
    with_betw_ratio = None
    infer_occur_rates = False
    minimum_intensity = {}
    sec_imts = []
    inputs = ()

    def __init__(self, **hparams):
        vars(self).update(hparams)

    @property
    def min_iml(self):
        try:
            imtls = self.imtls
        except AttributeError:
            imtls = self.hazard_imtls
        return numpy.array([1E-10 for imt in imtls])

    def get_max_iml(self):
        return numpy.full(len(self.imtls), numpy.nan)

    def get_reqv(self):
        if 'reqv' not in self.inputs:
            return
        return {key: valid.RjbEquivalent(value)
                for key, value in self.inputs['reqv'].items()}


class FarAwayRupture(Exception):
    """Raised if the rupture is outside the maximum distance for all sites"""


def get_num_distances(gsims):
    """
    :returns: the number of distances required for the given GSIMs
    """
    dists = set()
    for gsim in gsims:
        dists.update(gsim.REQUIRES_DISTANCES)
    return len(dists)


# NB: minimum_magnitude is ignored
def _interp(param, name, trt):
    try:
        mdd = param[name]
    except KeyError:
        return magdepdist([(MINMAG, 1000), (MAXMAG, 1000)])
    if isinstance(mdd, IntegrationDistance):
        return mdd(trt)
    elif isinstance(mdd, dict):
        if mdd:
            magdist = getdefault(mdd, trt)
        else:
            magdist = [(MINMAG, 1000), (MAXMAG, 1000)]
        return magdepdist(magdist)
    return mdd


def simple_cmaker(gsims, imts, **params):
    """
    :returns: a simplified ContextMaker for use in the tests
    """
    dic = dict(imtls={imt: [0] for imt in imts})
    dic.update(**params)
    return ContextMaker('*', gsims, dic)


# estimate of the contexts that the point sources underlying a gridded
# source would generate without gridding and without the pointsource
# distance approximation: for each magnitude, nphc contexts for each site
# within the magnitude distance, being nphc the number of nodal planes
# times the number of hypocenters; the distances are approximated with the
# distances `cdist` from the location of the gridded source
def _count_nogrid(src, cdist, magdist):
    cdist = numpy.sort(cdist)
    nctxs = 0
    for psrc in getattr(src, 'pointsources', [src]):
        mdists = [magdist[mag] for mag, _rate in
                  psrc.get_annual_occurrence_rates() if mag in magdist]
        nctxs += psrc.count_nphc() * numpy.searchsorted(
            cdist, mdists, 'right').sum()
    return nctxs


# generator of tuples (ks, rup_index, mag, magdist, planars, sites), being
# ks the indices of the pointsource distances (sorted) for which the
# planars must be used; called first in preclassical with a reduced sitecol
# and then in classical with a single distance; in the calibration of the
# pointsource_distance (see autogrid) the contexts for several distances
# are built at once, sharing the planars and the contexts
def _sextets(cmaker, src, sitecol, psdists):
    magdist = {mag: cmaker.maximum_distance(mag)
               for mag, _rate in src.get_annual_occurrence_rates()}
    # cmaker.maximum_distance(mag) can be 0 if outside the mag range, and
    # it is 0 for all the magnitudes if the source has no magnitude inside
    # the range, which can happen since for the sources modified by the
    # uncertainties the magnitude filtering is performed in the classical
    # workers and not in the preclassical (see filter_mag)
    valid = {mag: dist for mag, dist in magdist.items() if dist > 0}
    if not valid:  # the source is irrelevant, no site is in range
        return
    maxmag = max(valid)
    maxdist = valid[maxmag]
    cdist = sitecol.get_cdist(src.location)
    # Reuse the rupture radii while handling this source; get_psdist is
    # called once per rupture and recomputing the whole vector is expensive.
    radii = src._get_rupture_projection_radii()
    mask = cdist <= maxdist + src.max_radius(maxdist, radii)
    sites = sitecol.filter(mask)
    if sites is None:
        return
    if getattr(src, 'count_nogrid', False):  # see classical.store_grid
        cmaker.cfactor[4] += _count_nogrid(src, cdist[mask], valid)

    ks = tuple(range(len(psdists)))
    # splitting by magnitude
    if src.count_nphc() == 1:
        yield from _sextets_single(cmaker, src, magdist, ks, sites)
    else:
        yield from _sextets_multi(cmaker, src, magdist, ks, sites,
                                  cdist[mask], psdists, radii)


# sextets for the sources with one rupture per magnitude, i.e. a single
# nodal plane and hypocenter, the same for all the distances; if
# batch_point_sources is set, all the magnitudes are yielded at once
def _sextets_single(cmaker, src, magdist, ks, sites):
    minmag = cmaker.maximum_distance.x[0]
    maxmag = cmaker.maximum_distance.x[-1]
    with cmaker.ir_mon:
        # building planar geometries
        planardict = src.get_planar(cmaker.shift_hypo)
    if (getattr(cmaker, 'batch_point_sources', False) and
            not cmaker.fewsites):
        items = [(mag, pla[0]) for mag, pla in planardict.items()
                 if minmag <= mag <= maxmag]
        if items:
            mags = numpy.array([mag for mag, _pla in items])
            mdists = numpy.array([magdist[mag] for mag in mags])
            planars = numpy.concatenate(
                [pla for _mag, pla in items]).view(numpy.recarray)
            yield ks, 0, mags, mdists, [planars], sites
        return
    for m, (mag, pla) in enumerate(planardict.items()):
        if minmag <= mag <= maxmag:
            yield ks, m, mag, magdist[mag], pla, sites


# sextets for the sources with several nodal planes/hypocenters (including
# the collapsed point sources): for each magnitude the sites far from the
# source use the mean rupture, while the close sites use all the ruptures;
# cd are the distances of the sites from the location of the source
def _sextets_multi(cmaker, src, magdist, ks, sites, cd, psdists, radii):
    minmag = cmaker.maximum_distance.x[0]
    maxmag = cmaker.maximum_distance.x[-1]
    # NB: the planar geometries are built only for the sources with close
    # sites; for the collapsed point sources they are built for all the
    # underlying point sources, so they are expensive and they are needed
    # only if some site is within the pointsource distance (in alaska
    # building them upfront was taking 1/3 of the total runtime)
    planardict = None
    for m, rup in enumerate(src.iruptures()):
        mag = rup.mag
        if mag > maxmag or mag < minmag:
            continue
        mdist = magdist[mag]
        # far sites use the mean rupture from src.iruptures(),
        # close sites use all the nodal planes/hypocenters
        meanpla = [rup.surface.array.reshape(-1, 3)]
        # NB: having a good psdist is essential for performance!
        psdist = numpy.array([src.get_psdist(m, mag, psd, magdist, radii)
                              for psd in psdists])
        # a site of band i, i.e. psdist[i-1] < cd <= psdist[i], is far
        # for the distances before i and close for the others
        bands = numpy.searchsorted(psdist, cd)
        if (bands < len(ks)).any():  # some site is close
            if planardict is None:
                with cmaker.ir_mon:
                    # building planar geometries
                    planardict = src.get_planar(cmaker.shift_hypo)
            allpla = planardict[mag]
        if cmaker.fewsites:
            # all the sites are far for the distances without close sites
            nfar = bands.min()
            if nfar:  # common for small mag
                yield ks[:nfar], m, mag, mdist, meanpla, sites
            if nfar < len(ks):  # something is close
                yield ks[nfar:], m, mag, mdist, allpla, sites
            continue
        for i in range(1, len(ks) + 1):
            far = sites.filter(bands == i)
            if far is not None:
                yield ks[:i], m, mag, mdist, meanpla, far
        for i in range(len(ks)):
            close = sites.filter(bands == i)
            if close is not None:
                yield ks[i:], m, mag, mdist, allpla, close


def collapse_ctx(ctx, rparams, dparams, prec):
    """
    Merge rows for the same site with matching rupture parameters and
    binned distances. Round dip, strike, rake and width to one decimal
    place for matching; compare other rupture parameters exactly,
    considering NaN equal to NaN. Sum occurrence rates and average
    distances with those rates as weights. Nonpoissonian contexts are
    unchanged.

    :param ctx: context recarray with sids and occurrence_rate fields
    :param rparams: rupture parameter names; dip, strike, rake and width
                   are rounded, other parameters are kept exact
    :param dparams: distance parameter names; rrup is always included
    :param prec: positive bin width on sign(d) * log(1 + abs(d))
    :returns: collapsed recarray, or ctx if no rows are merged

    Parameter names absent from ctx are ignored. Distances are grouped
    by rounding their transformed values divided by prec.

    The first two rows below share a site, magnitude and distance bin.
    Their rates sum to 0.04 and their weighted distance is 106.15 km.
    The third row stays separate because it belongs to another site.

    >>> ctx = numpy.rec.fromarrays(
    ...     [[0, 0, 1], [6.5] * 3, [106., 106.2, 106.], [.01, .03, .02]],
    ...     names='sids,mag,rrup,occurrence_rate')
    >>> out = collapse_ctx(ctx, {'mag'}, {'rrup'}, prec=.01)
    >>> out.sids.tolist()
    [0, 1]
    >>> out.occurrence_rate.round(2).tolist()
    [0.04, 0.02]
    >>> out.rrup.round(2).tolist()
    [106.15, 106.0]
    """
    if len(ctx) < 2 or not numpy.isfinite(ctx.occurrence_rate).all():
        return ctx  # nothing to collapse or nonpoissonian ruptures
    names = set(ctx.dtype.names)
    dparams = sorted((set(dparams) | {'rrup'}) & names)
    cols = _rup_key_cols(ctx, rparams)  # sids and rounded rupture params
    for par in dparams:
        d = ctx[par]
        logd = numpy.sign(d) * numpy.log1p(numpy.abs(d))
        cols.append(numpy.round(logd / prec).astype(numpy.int64))
    # For the doctest, column_stack(cols) is [[0., 6.5, 467.],
    #                                       [0., 6.5, 467.],
    #                                       [1., 6.5, 467.]]:
    # Fields: sids, mag (unchanged), rrup (distance bin).
    # Equal rows are merged.
    idx, inv = _groups(cols)
    if len(idx) == len(ctx):
        return ctx
    rates = ctx.occurrence_rate
    tot = numpy.bincount(inv, rates)
    out = ctx[idx]  # a copy
    for par in dparams:
        out[par] = numpy.bincount(inv, rates * ctx[par]) / tot
    out.occurrence_rate = tot
    return out


def _key_col(values, par):
    # values of a rupture parameter used as grouping key in collapse_ctx: the
    # angles are rounded to 0.1 degrees and the width to 0.1 km, since the
    # widths of the ruptures of a fault differ by mesh noise (5.987 vs 6 km)
    # and would block the merges; NaN compares unequal to itself, so the
    # parameters which are not defined (all NaN, e.g. crjb) become a sentinel
    if par in {'dip', 'strike', 'rake', 'width'}:
        values = numpy.round(values, 1)
    if values.dtype.kind == 'f' and numpy.isnan(values).any():
        values = numpy.where(numpy.isnan(values), -999., values)
    return values


def _rup_key_cols(ctx, rparams):
    # grouping key of collapse_ctx without the distances: the site IDs and
    # the rupture parameters, rounded as in _key_col
    names = set(ctx.dtype.names)
    return [ctx['sids'].astype(numpy.int64)] + [
        _key_col(ctx[par], par) for par in sorted(set(rparams) & names)]


def _groups(cols):
    # group the equal rows of the key columns, as numpy.unique(column_stack(
    # cols), axis=0, return_index=True, return_inverse=True) does, but about
    # twice as fast: a stable lexsort and a diff; returns the index of the
    # first row of each group and the group of each row
    order = numpy.lexsort(cols[::-1])
    new = numpy.zeros(len(order), bool)
    new[:1] = True
    for col in cols:
        c = col[order]
        new[1:] |= c[1:] != c[:-1]
    inv = numpy.empty(len(order), numpy.int64)
    inv[order] = numpy.cumsum(new) - 1
    return order[new], inv


# helper used to populate contexts for planar ruptures
def _get_ctx_planar(cmaker, builder, mag, mrate, magi, planar, sites,
                    src_id, src_offset, tom):
    zeroctx = builder.zeros((len(planar), len(sites)))  # shape (N, U)
    if cmaker.fewsites:
        offset = src_offset + magi * len(planar)
        rup_ids = zeroctx['rup_id'].T  # numpy trick, shape (U, N)
        rup_ids[:] = numpy.arange(offset, offset+len(planar))

    # computing distances
    rrup, xx, yy = project(planar, sites.xyz)  # (3, U, N)
    # get the closest points on the surface
    closest_keys = cmaker.REQUIRES_DISTANCES & CLOSEST_KEYS
    if cmaker.fewsites or closest_keys:
        closest = project_back(planar, xx, yy)  # (3, U, N)
    # set distances
    zeroctx['rrup'] = rrup
    for par in cmaker.REQUIRES_DISTANCES - {'rrup'} - closest_keys:
        zeroctx[par] = get_distances_planar(planar, sites, par)
    for par in cmaker.REQUIRES_DISTANCES - closest_keys:
        dst = zeroctx[par]
        if cmaker.minimum_distance:
            dst[dst < cmaker.minimum_distance] = cmaker.minimum_distance

    # ctx has shape (U, N), ctxt (N, U)
    ctxt = zeroctx.T  # smart trick taking advantage of numpy magic
    ctxt['src_id'] = src_id

    # setting rupture parameters
    for par in cmaker.ruptparams:
        if par == 'mag':
            ctxt[par] = mag
        elif par == 'occurrence_rate':
            ctxt[par] = mrate * planar.wlr[:, 2]  # shape U-> (N, U)
        elif par == 'width':
            ctxt[par] = planar.wlr[:, 0]
        elif par == 'strike':
            ctxt[par] = planar.sdr[:, 0]
        elif par == 'dip':
            ctxt[par] = planar.sdr[:, 1]
        elif par == 'rake':
            ctxt[par] = planar.sdr[:, 2]
        elif par == 'ztor':  # top edge depth
            ctxt[par] = planar.corners[:, 2, 0]
        elif par == 'zbot':  # bottom edge depth
            ctxt[par] = planar.corners[:, 2, 3]
        elif par == 'hypo_lon':
            ctxt[par] = planar.hypo[:, 0]
        elif par == 'hypo_lat':
            ctxt[par] = planar.hypo[:, 1]
        elif par == 'hypo_depth':
            ctxt[par] = planar.hypo[:, 2]

    if cmaker.fewsites or closest_keys:
        zeroctx['clon'] = closest[0]
        zeroctx['clat'] = closest[1]

    # setting site parameters
    for par in cmaker.siteparams:
        zeroctx[par] = sites.array[par]  # shape N-> (U, N)
    if hasattr(tom, 'get_pmf'):  # NegativeBinomialTOM
        # read Probability Mass Function from model and reshape it
        # into predetermined shape of probs_occur
        # NB: in case_79 zeroctx['probs_occur'] has shape (2, 1, 10)
        # where (2, 1) = (len(planar), len(sites))
        pmf = tom.get_pmf(planar.wlr[:, 2] * mrate)
        zeroctx['probs_occur'] = pmf[:, numpy.newaxis, :]

    return zeroctx.flatten()  # shape N*U


def genctxs_Pp(src, sitecol, cmaker, prec=0, psdists=()):
    """
    Context generator for point sources and collapsed point sources;
    the contexts are collapsed with precision `prec` if it is nonzero.
    Yields pairs (ks, ctx), being ks the indices of the pointsource
    distances `psdists` (sorted, by default the one of the cmaker)
    for which the context array is valid
    """
    psdists = psdists or [cmaker.pointsource_distance]
    dd = cmaker.defaultdict.copy()
    tom = getattr(src, 'temporal_occurrence_model', None)

    if tom and isinstance(tom, NegativeBinomialTOM):
        dd['probs_occur'] = numpy.zeros_like(NegativeBinomialTOM.x)
    else:
        dd['probs_occur'] = numpy.zeros(0)

    builder = RecordBuilder(**dd)
    cmaker.siteparams = [par for par in sitecol.array.dtype.names
                         if par in dd]
    cmaker.ruptparams = cmaker.REQUIRES_RUPTURE_PARAMETERS | {'occurrence_rate'}

    mrate = dict(src.get_annual_occurrence_rates())
    for ks, magi, mag, magdist, planars, sites in _sextets(
            cmaker, src, sitecol, psdists):
        if not planars:
            continue
        elif len(planars) > 1:  # when using ps_grid_spacing, case_43
            # CollapsedPointSource.get_planar() has already normalized each
            # source block by its own magnitude rate.
            pla = numpy.concatenate(planars).view(numpy.recarray)
        else:
            pla = planars[0]
        batched = isinstance(mag, numpy.ndarray)
        rate = numpy.array([mrate[m] for m in mag]) if batched else mrate[mag]
        # building contexts
        with cmaker.ctx_mon:
            ctx = _get_ctx_planar(cmaker, builder, mag, rate, magi,
                                  pla, sites, src.id, src.offset, tom)
        if batched:
            magdist = numpy.repeat(magdist, len(sites))
            cmaker.ctx_mon.counts += len(mag) - 1
        ctxt = ctx[ctx.rrup < magdist]
        if getattr(src, 'count_nogrid', False):
            cmaker.cfactor[2] += len(ctxt)
        # summing the rates is exact only for Poissonian occurrences
        poissonian = not isinstance(tom, NegativeBinomialTOM)
        if prec and poissonian and len(ctxt):
            nctxt = len(ctxt)
            ctxt = collapse_ctx(ctxt, cmaker.REQUIRES_RUPTURE_PARAMETERS,
                                 cmaker.REQUIRES_DISTANCES, prec)
            cmaker.cfactor[1] += nctxt - len(ctxt)  # removed by collapsing
        if len(ctxt):
            yield ks, ctxt


def estimate_nctxs(cmaker, srcs, sitecol):
    """
    Fast estimate of the number of contexts generated by point sources
    (see genctxs_Pp). For each magnitude a source generates a context for
    each site within the magnitude distance, plus nphc - 1 contexts for
    each site within the pointsource distance, being nphc the number of
    nodal planes times the number of hypocenters. The rupture distances
    are approximated with the distances from the source location, so that
    the number of pairs (source, site) within a distance is computed with
    SiteCollection.count_close for each group of sources with the same
    magnitudes and rupture radii, reusing the site collection's KDTree.

    :returns: the estimated number of contexts, an integer
    """
    groups = {}
    for src in srcs:
        mags = tuple(mag for mag, _rate in src.get_annual_occurrence_rates())
        nphc = src.count_nphc()
        # With one rupture per magnitude, close and far sites use it alike.
        radii = (() if nphc == 1 else
                 tuple(src._get_rupture_projection_radii()))
        key = (nphc, mags, radii)
        groups.setdefault(key, []).append(src)
    fewsites = len(sitecol.complete) <= cmaker.max_sites_disagg
    nctxs = 0
    for (nphc, mags, radii), group in groups.items():
        mesh = Mesh.from_points_list([src.location for src in group])
        magdist = {mag: cmaker.maximum_distance(mag) for mag in mags}
        previous_mdist = None
        for m, mag in enumerate(mags):
            mdist = magdist[mag]
            if mdist <= 0:  # also excludes magnitudes outside the range
                continue
            # Constant integration distances are common across magnitudes.
            if mdist != previous_mdist:
                mcnt = sitecol.count_close(mesh, mdist)
                previous_mdist = mdist
            if nphc == 1:
                nctxs += mcnt.sum()
                continue
            psdist = group[0].get_psdist(
                m, mag, cmaker.pointsource_distance, magdist, radii)
            # Count pairs within the magnitude and pointsource distances.
            pcnt = (mcnt if psdist >= mdist else
                    sitecol.count_close(mesh, psdist))
            if fewsites:  # the close and far sites are not separated
                nctxs += (mcnt * numpy.where(pcnt > 0, nphc, 1)).sum()
            else:
                nctxs += mcnt.sum() + (nphc - 1) * pcnt.sum()
    return int(nctxs)


# this is the critical function for the performance of the classical calculator
# the performance is dominated by the CPU cache, i.e. large arrays are slow
# the only way to speedup is to reduce the maximum_distance, then the array
# will become shorter in the N dimension (number of affected sites), or to
# collapse the ruptures, then the survival function will be called fewer times;
# the loops are fused, i.e. no temporary arrays are allocated, and
# _truncnorm_sf_cubic skips evaluations beyond the zero-PoE cutoff;
# when a table of the PoE curve is available (see _build_tabs) the PoEs
# of a row are interpolated from it instead, which is much faster
F32_0 = numpy.float32(0.)
F32_1 = numpy.float32(1.)


@compile("int64(float32[:], float32[:])")
def _nonzero_levels(T, D):
    # number of levels with T or D nonzero in a row of a table, i.e. with
    # x <= tmax: the condition holds for the first levels only, since the
    # levels are ascending, so it is found by bisection; the interpolated
    # PoEs of the other levels are exactly zero, since the row before has
    # zeros at the same levels
    lo, hi = 0, len(T)
    while lo < hi:
        mid = (lo + hi) // 2
        if T[mid] > 0. or D[mid] > 0.:
            lo = mid + 1
        else:
            hi = mid
    return lo


@compile("void(float32[:,::1], float32[:,::1], float64, float32[::1])")
def _interp_row(T, D, u, o):
    # cubic Hermite interpolation of the tabulated curve at the grid
    # coordinate u, with float32 coefficients to vectorize in float32;
    # the levels of a row are contiguous, so the loop is vectorized
    k = int(u)
    f = u - k
    f2 = f * f
    f3 = f2 * f
    h00 = numpy.float32(2*f3 - 3*f2 + 1)
    h10 = numpy.float32(f3 - 2*f2 + f)
    h01 = numpy.float32(-2*f3 + 3*f2)
    h11 = numpy.float32(f3 - f2)
    nl = _nonzero_levels(T[k + 1], D[k + 1])
    for lvl in range(nl):
        v = (h00 * T[k, lvl] + h10 * D[k, lvl] +
             h01 * T[k + 1, lvl] + h11 * D[k + 1, lvl])
        o[lvl] = min(max(v, F32_0), F32_1)
    o[nl:] = 0.


@compile("void(float64[::1], float64, float64, float64, float64, float64,"
         " float32[::1])")
def _direct_row(ll, mea, std, phi_b, tmax, scale, o):
    # PoEs of a row computed directly from the truncated normal
    for lvl in range(len(ll)):
        x = (ll[lvl] - mea) / std
        if x > tmax:
            # the levels are ascending, so the PoEs of the following
            # ones are zero too: fill them and stop
            o[lvl:] = 0.
            break
        o[lvl] = _truncnorm_sf_cubic(phi_b, tmax, scale, x)


# NB: the tables are numba typed lists of C-contiguous float32 arrays;
# the output must be C-contiguous too, so that the loop on the levels
# is vectorized
@compile("(float64[:,:,:,:], float64[:,::1], float64, float64,"
         " ListType(float32[:,::1]), ListType(float32[:,::1]),"
         " float64[:,:], float64[:,:], boolean[:,:], boolean[:], int64,"
         " float32[:,:,::1])")
def _set_poes_(mst, loglevels, phi_b, tmax, Ts, Ds, mu0, h, ok, regular,
               start, out):
    # mst has shape (2+, G, M, N); out has shape (G, n, M * L1) and is
    # filled with the PoEs of the rows start:start+n for the regular
    # gsims; the table is used when available and the mean is inside it
    M, L1 = loglevels.shape
    G, N = out.shape[:2]
    scale = 1. / (2*phi_b - 1) if .75 <= phi_b <= 1. else 0.
    for g in range(G):
        if not regular[g]:
            continue
        for m in range(M):
            # the tables are taken outside the loop on the rows, since
            # accessing a typed list is slow
            T = Ts[g * M + m]
            D = Ds[g * M + m]
            kmax = len(T) - 2  # so that k + 1 is a valid index
            for n in range(N):
                mea = mst[0, g, m, start + n]
                o = out[g, n, m * L1:(m + 1) * L1]
                u = (mea - mu0[g, m]) / h[g, m]
                if ok[g, m] and 0. <= u <= kmax:  # NaN/inf means fail here
                    _interp_row(T, D, u, o)
                else:  # direct computation, also for means outside the table
                    _direct_row(loglevels[m], mea, mst[1, g, m, start + n],
                                phi_b, tmax, scale, o)


# the table of the PoE curve P(mu) = S((ll - mu) / sigma) is computed on
# a grid of means with step TAB_STEP * sigma: the cubic Hermite
# interpolation has an error of ~6e-8 for truncation levels of 5 and
# ~1e-6 for 4; the curve has a kink at the truncation, which makes the
# error ~ 0.14 * TAB_STEP * phi(tmax) / z, so the tables are not used
# for tmax < TAB_MIN_TMAX (error above 1e-5), where the direct kernel runs
TAB_STEP = .05
TAB_MIN_TMAX = 3.5
SQRT2PI = math.sqrt(2 * math.pi)


@compile("(float64[:], float64, float64, float64, float64, float64,"
         " float32[:,:], float32[:,:])")
def _build_tab_(ll, sigma, mu0, h, phi_b, tmax, T, D):
    # T[k, l] = S((ll[l] - mu_k) / sigma) for mu_k = mu0 + k * h, while
    # D[k, l] = h * dT/dmu (zero beyond the truncation) is the derivative
    # used by the Hermite interpolation
    scale = 1. / (2*phi_b - 1) if .75 <= phi_b <= 1. else 0.
    z = 2*phi_b - 1
    for k in range(len(T)):
        mu = mu0 + k * h
        for lvl in range(len(ll)):
            x = (ll[lvl] - mu) / sigma
            T[k, lvl] = _truncnorm_sf_cubic(phi_b, tmax, scale, x)
            if -tmax <= x <= tmax:
                D[k, lvl] = h * math.exp(-x*x/2) / SQRT2PI / z / sigma
            else:
                D[k, lvl] = 0.


# cache of the tables of the PoE curves, shared by all the chunks of a
# process: (loglevels, sigma, phi_b) -> (mu0, h, T, D); it is emptied
# when it uses more than MAX_TAB_BYTES; since a table depends only on its
# key, the PoEs do not depend on the chunks computed before
TAB_CACHE = {}
MAX_TAB_BYTES = 200 * 2**20  # max memory of the cache per process (core)
TAB_CACHE_BYTES = [0]  # bytes used by the cache, a list to be mutable
_NO_TAB = numpy.zeros((1, 1), F32)  # placeholder, never accessed
_NO_TABS = {}  # (G, M) -> placeholder for _set_poes_, see _no_tabs


def _typed(arrays):
    # a numba typed list of arrays
    lst = List()
    for arr in arrays:
        lst.append(arr)
    return lst


def _no_tabs(G, M):
    # placeholder for _set_poes_ when no table is available
    if (G, M) not in _NO_TABS:
        _NO_TABS[G, M] = (
            _typed([_NO_TAB] * (G * M)), _typed([_NO_TAB] * (G * M)),
            numpy.zeros((G, M)), numpy.ones((G, M)),
            numpy.zeros((G, M), bool))
    return _NO_TABS[G, M]


def _get_tab(ll, sigma, phi_b, tmax):
    # returns (mu0, h, T, D); the table covers the means where the PoE
    # curve is not constant, i.e. from ll[0] - tmax * sigma to
    # ll[-1] + tmax * sigma, with a spare point on each side
    key = (ll.tobytes(), sigma, phi_b)
    tab = TAB_CACHE.get(key)
    if tab is not None:
        return tab
    if TAB_CACHE_BYTES[0] > MAX_TAB_BYTES:  # free the memory
        TAB_CACHE.clear()
        TAB_CACHE_BYTES[0] = 0
    h = sigma * TAB_STEP
    K = math.ceil((ll[-1] - ll[0] + 2 * tmax * sigma) / h) + 3
    mu0 = ll[0] - tmax * sigma - h
    T = numpy.empty((K, len(ll)), F32)
    D = numpy.empty_like(T)
    _build_tab_(ll, sigma, mu0, h, phi_b, tmax, T, D)
    tab = TAB_CACHE[key] = (mu0, h, T, D)
    TAB_CACHE_BYTES[0] += T.nbytes + D.nbytes
    return tab


def log_tab_cache(cmakers, mags_by_trt, num_cores):
    """
    Log the upper limit of the memory used by the cache of the PoE tables,
    per core and in total, and the number of tables that could be built
    (at most one per magnitude, gsim and IMT of each ContextMaker)

    :param cmakers: an iterable of ContextMakers
    :param mags_by_trt: dictionary TRT -> magnitudes (or empty)
    :param num_cores: the number of cores used by the calculation
    """
    tables = 0
    for cm in cmakers:
        mags = mags_by_trt.get(cm.trt, ()) if mags_by_trt else ()
        M = cm.loglevels.array.shape[0]
        tables += len(mags) * len(cm.gsims) * M
    mb = MAX_TAB_BYTES / 2**20
    logging.info('PoE tables cache: at most %.0f MB per core, i.e. %.1f GB '
                 'for %d cores; up to %d tables', mb,
                 mb * num_cores / 2**10, num_cores, tables)


def _build_tabs(mst, loglevels, phi_b, regular=None):
    """
    :param mst: means and standard deviations of shape (2+, G, M, N)
    :param loglevels: intensity levels of shape (M, L1)
    :param phi_b: ndtr(truncation_level)
    :param regular: if given, a boolean array of G flags (no table for
        the gsims with a False flag)
    :returns:
        a tuple (Ts, Ds, mu0, h, ok) with Ts and Ds numba typed lists of
        G * M arrays, and mu0, h, ok of shape (G, M), or None if no table
        is usable; ok[g, m] is True when the table can be used, i.e.
        when sigma is positive and the same for all the N rows
    """
    G, M = mst.shape[1:3]
    tmax = get_tmax(phi_b)
    if not TAB_MIN_TMAX <= tmax < numpy.inf:
        return None
    sig = mst[1, :, :, 0]
    ok = (mst[1] == sig[:, :, None]).all(axis=2) & (sig > 0)
    if regular is not None:
        ok &= regular[:, None]
    if not ok.any():
        return None
    Ts, Ds = [], []
    mu0 = numpy.zeros((G, M))
    h = numpy.ones((G, M))
    for g in range(G):
        for m in range(M):
            if ok[g, m]:
                mu0[g, m], h[g, m], T, D = _get_tab(
                    loglevels[m], sig[g, m], phi_b, tmax)
            else:
                T = D = _NO_TAB
            Ts.append(T)
            Ds.append(D)
    return _typed(Ts), _typed(Ds), mu0, h, ok


_ONE_REGULAR = numpy.ones(1, bool)


def _set_poes(mean_std, loglevels, phi_b, out, tabs=None):
    # mean_std has shape (2, M, N) and out shape (N, L): a single gsim
    if tabs is None:
        tabs = _no_tabs(1, loglevels.shape[0])
    _set_poes_(mean_std[:, None], loglevels, phi_b, get_tmax(phi_b),
               *tabs, _ONE_REGULAR, 0, out[None])


def _is_regular(gsim):
    # True for the gsims computed by _set_poes_ in _gen_chunk_poes, False
    # for the ones requiring the special cases in set_poes
    return not (hasattr(gsim, 'weights_signs') or
                hasattr(gsim, 'mixture_model') or hasattr(gsim, 'weights'))


def _zero_imts(gsim, imts, L1, out):
    # set to zero the PoEs of the IMTs with weight 0, set by the engine
    # when parsing the gsim logictree, see _build_branches; out has
    # shape (N, L)
    imtweight = getattr(gsim, 'weight', None)  # ImtWeight or None
    if imtweight:
        for m, imt in enumerate(imts):
            if imtweight.dic.get(imt) == 0:
                out[:, m * L1:(m + 1) * L1] = 0


def _fix(gsimdict, betw):
    if betw:
        out = {}
        for gsim, uints in gsimdict.items():
            if len(gsim.DEFINED_FOR_STANDARD_DEVIATION_TYPES) == 1:
                out[valid.modified_gsim(gsim, add_between_within_stds=betw)] \
                    = uints
            else:
                out[gsim] = uints
        return out
    return gsimdict


class ContextMaker(object):
    """
    A class to manage the creation of contexts and to compute mean/stddevs
    and possibly PoEs.

    :param trt: tectonic region type string
    :param gsims: list of GSIMs or a dictionary gsim -> rlz indices
    :param oq:
       dictionary of parameters like the maximum_distance, the IMTLs,
       the investigation time, etc, or an OqParam instance
    :param extraparams:
       additional site parameters to consider, used only in the tests

    NB: the trt can be different from the tectonic region type for which
    the underlying GSIMs are defined. This is intentional.
    """
    REQUIRES = ['DISTANCES', 'SITES_PARAMETERS', 'RUPTURE_PARAMETERS']
    deltagetter = None
    fewsites = False
    ilabel = None
    tom = None
    cluster = None  # set in RmapMaker
    source_mb = 0  # set in build_dparam
    dt = 0

    @property
    def cross_correl(self):
        """Compatibility alias for the total-residual correlation model."""
        return self.total_residual_correlation_model

    @cross_correl.setter
    def cross_correl(self, model):
        self.total_residual_correlation_model = model

    def __init__(self, trt, gsims, oq, monitor=Monitor(), extraparams=()):
        self.trt = trt
        if isinstance(oq, dict):
            # this happens when instantiating RuptureData in extract.py
            param = oq
            oq = Oq(**param)
            self.mags = param.get('mags', ())  # list of strings %.2f
            self.total_residual_correlation_model = param.get(
                'total_residual_correlation_model',
                param.get('cross_correl'))
        else:  # OqParam
            param = vars(oq)
            param['reqv'] = oq.get_reqv()
            param['af'] = getattr(oq, 'af', None)
            try:
                resolver = oq.get_total_residual_correlation_model
            except AttributeError:
                self.total_residual_correlation_model = getattr(
                    oq, 'total_residual_correlation_model', None)
                if self.total_residual_correlation_model is None:
                    self.total_residual_correlation_model = getattr(
                        oq, 'cross_correl', None)
            else:
                self.total_residual_correlation_model = resolver()
            self.imtls = oq.imtls
            try:
                self.mags = oq.mags_by_trt[trt]
            except AttributeError:
                self.mags = ()
            except KeyError:  # missing TRT but there is only one
                [(_, self.mags)] = oq.mags_by_trt.items()

        if oq.with_betw_ratio:
            betw_ratio = {'with_betw_ratio': oq.with_betw_ratio}
        elif oq.impact:
            betw_ratio = {'with_betw_ratio': 1.7}  # same as in GEESE
        else:
            betw_ratio = {}
        if isinstance(gsims, dict):
            self.gsims = _fix(gsims, betw_ratio)
        else:
            self.gsims = _fix({gsim: U32([i]) for i, gsim in enumerate(gsims)},
                              betw_ratio)
        # NB: gsim_idx is the index of each gsim in the list, i.e. the id
        # identifying a gsim of the group; it is used to label the GMFs
        # (see calc.gmf) and the contexts (see the gid column of the rup
        # dataframe)
        self.gsim_idx = numpy.arange(len(gsims), dtype=numpy.uint16)
        self._gid = None  # explicit output binding for postprocessors
        self.oq = oq
        self.monitor = monitor
        self._init1(param)
        self._init2(param, extraparams)
        self.set_imts_conv()
        self.init_monitoring(self.monitor)

    def _init1(self, param):
        self.dparam = {}  # multifault cache
        self.dparam_sids = None  # the sites of the multifault cache
        if 'poes' in param:
            self.poes = param['poes']
        if 'imtls' in param:
            for imt in param['imtls']:
                if not isinstance(imt, str):
                    raise TypeError('Expected string, got %s' % type(imt))
            self.imtls = param['imtls']
        elif 'hazard_imtls' in param:
            self.imtls = imt_module.dictarray(param['hazard_imtls'])
        elif not hasattr(self, 'imtls'):
            raise KeyError('Missing imtls in ContextMaker!')
        self.max_sites_disagg = param.get('max_sites_disagg', 10)
        self.disagg_by_src = param.get('disagg_by_src', False)
        self.horiz_comp_target = imc_conversion.target_from_name(
            param.get('horiz_comp_to', ''))
        self.maximum_distance = _interp(param, 'maximum_distance', self.trt)
        if 'pointsource_distance' not in param:
            self.pointsource_distance = float(
                config.performance.pointsource_distance)
        else:
            self.pointsource_distance = getdefault(
                param['pointsource_distance'], self.trt)
        self.minimum_distance = param.get('minimum_distance', 0)
        self.investigation_time = param.get('investigation_time')
        self.ses_seed = param.get('ses_seed', 42)
        self.ses_per_logic_tree_path = param.get('ses_per_logic_tree_path', 1)
        self.truncation_level = param.get('truncation_level', 99.)
        self.truncation_level_between = param.get('truncation_level_between')
        if self.truncation_level_between is None:
            self.truncation_level_between = self.truncation_level
        self.truncation_level_within = param.get('truncation_level_within')
        if self.truncation_level_within is None:
            self.truncation_level_within = self.truncation_level
        self.phi_b = ndtr(self.truncation_level)
        self.num_epsilon_bins = param.get('num_epsilon_bins', 1)
        self.disagg_bin_edges = param.get('disagg_bin_edges', {})
        self.ps_grid_spacing = param.get('ps_grid_spacing')
        self.collapse_precision = param.get('collapse_precision', 0)
        self.split_sources = self.oq.split_sources

    def _init2(self, param, extraparams):
        for req in self.REQUIRES:
            reqset = set()
            for gsim in self.gsims:
                reqset.update(getattr(gsim, 'REQUIRES_' + req))
                if getattr(self.oq, 'af', None) and req == 'SITES_PARAMETERS':
                    reqset.add('ampcode')
            setattr(self, 'REQUIRES_' + req, reqset)
        self.min_iml = self.oq.min_iml
        self.reqv = param.get('reqv')
        if self.reqv is not None:
            self.REQUIRES_DISTANCES.add('repi')
        # NB: REQUIRES_DISTANCES is empty when gsims = [FromFile]
        REQUIRES_DISTANCES = self.REQUIRES_DISTANCES | {'rrup'}
        reqs = (sorted(self.REQUIRES_RUPTURE_PARAMETERS) +
                sorted(self.REQUIRES_SITES_PARAMETERS | set(extraparams)) +
                sorted(REQUIRES_DISTANCES))
        dic = {}
        for req in reqs:
            if req in site_param_dt:
                dt = site_param_dt[req]
                if isinstance(dt, tuple):  # (string_, size)
                    dic[req] = b'X' * dt[1]
                else:
                    dic[req] = dt(0)
            else:
                dic[req] = 0.
        dic['src_id'] = I32(0)
        dic['rup_id'] = U32(0)
        dic['sids'] = U32(0)
        dic['rrup'] = F64(0)
        dic['occurrence_rate'] = F64(0)
        self.defaultdict = dic
        self.shift_hypo = param.get('shift_hypo')

    def init_monitoring(self, monitor):
        # instantiating child monitors, may be called in the workers
        self.gmf_mon = monitor('computing mean_std', measuremem=False)
        self.poe_mon = monitor('get_poes', measuremem=False)
        self.ir_mon = monitor('iter_ruptures', measuremem=False)
        self.sec_mon = monitor('building dparam', measuremem=False)
        self.delta_mon = monitor('getting delta_rates', measuremem=False)
        # NB: building the contexts (distances + rupture parameters +
        # recarray) is by far the most expensive operation of the classical
        # calculator, so it is monitored even if the monitor is entered
        # once per rupture; the counts tell how many ruptures were
        # considered (the ruptures beyond the integration time included)
        self.ctx_mon = monitor('building contexts', measuremem=False)
        # the updates of the probability maps of the variants, see
        # rmap_maker.update_variants
        self.upd_mon = monitor('updating pnes', measuremem=False)
        self.task_no = getattr(monitor, 'task_no', 0)
        self.out_no = getattr(monitor, 'out_no', self.task_no)
        # [0] contexts after collapsing, [1] removed by collapse_precision,
        # [2] contexts before collapse_precision for the gridding baseline,
        # [3] contexts saved by the variant sources optimization, i.e. the
        # extra contexts the variants would generate if computed separately
        # (see rmap_maker.update_variants), [4] estimated contexts of the
        # gridded point sources without gridding (see _count_nogrid)
        self.cfactor = numpy.zeros(5)

    def copy(self, **kw):
        """
        :returns: a copy of the ContextMaker with modified attributes
        """
        new = copy.copy(self)
        for k, v in kw.items():
            setattr(new, k, v)
        if 'imtls' in kw:
            new.set_imts_conv()
        return new

    def restrict(self, imts, step=1):
        """
        :param imts: a list of IMT strings subset of the full list
        :param step: keep one level every step (default all the levels)
        :returns: a new ContextMaker involving less IMTs (and levels)
        """
        new = copy.copy(self)
        new.imtls = DictArray({imt: self.imtls[imt][::step] for imt in imts})
        new.set_imts_conv()
        return new

    def set_imts_conv(self):
        """
        Set the .imts list and .conv dictionary for the horizontal component
        conversion (if any). Also set the .loglevels.
        """
        self.loglevels = DictArray(self.imtls) if self.imtls else {}
        with warnings.catch_warnings():
            # avoid RuntimeWarning: divide by zero encountered in log
            warnings.simplefilter("ignore")
            for imt, imls in self.imtls.items():
                if imt != 'MMI':
                    self.loglevels[imt] = numpy.log(imls)
        self.imts = tuple(imt_module.from_string(im) for im in self.imtls)
        # per-gsim, per-imt horizontal-component conversion steps; each
        # entry is a tuple of (kind, conv_median, conv_sigma, ratio_sigma)
        # steps produced by imc_conversion.apply_conversion, converting the
        # gsim's native component to self.horiz_comp_target
        self.conv = {}
        tgt = self.horiz_comp_target
        if tgt is None:
            return  # do not convert
        for gsim in self.gsims:
            self.conv[gsim] = {}
            src = gsim.DEFINED_FOR_INTENSITY_MEASURE_COMPONENT
            if not src:  # for GMPETables
                continue
            if not isinstance(src, IMC):
                raise ValueError(
                    f"{gsim.__class__.__name__}."
                    f"DEFINED_FOR_INTENSITY_MEASURE_COMPONENT "
                    f"is not an instance of const.IMC")
            if src is tgt:
                continue  # already in the target component
            if not imc_conversion.can_convert(src, tgt):
                imc_conversion.log_unsupported(
                    gsim.__class__.__name__, src, tgt)
                continue
            self.conv[gsim] = {
                imt: imc_conversion.apply_conversion(src, tgt, imt)
                for imt in self.imts}

    @property
    def gid(self):
        """
        :returns: the ids of the columns of the rates generated by this
            cmaker, i.e. the gids of an index of rate attribution if the
            cmaker has an explicit output binding, otherwise
            the gsim_idx, since for a whole group the ids of the rates
            and the indexes of the gsims coincide
        """
        return self.gsim_idx if self._gid is None else self._gid

    @gid.setter
    def gid(self, gids):
        self._gid = gids

    def split(self, blocksize):
        """
        Split the ContextMaker by blocks of GSIMs
        """
        for gsim_idx, wei, gsims in zip(block_splitter(self.gsim_idx,
                                                       blocksize),
                                         block_splitter(self.wei, blocksize),
                                         block_splitter(self.gsims,
                                                        blocksize)):
            new = copy.copy(self)
            new.gsims = gsims
            new.gsim_idx = gsim_idx
            new.wei = wei
            yield new

    def apply_horiz_comp_conv(self, mean_stds, gsim):
        """
        Convert ground-motion from the GSIM's native horizontal component
        to "horiz_comp_target".

        The ratio used for each component pair is (SA source listed;
        PGA/PGV come from BB06 Table 2 or the BK17 electronic
        supplement as applicable):

        - GMRotI50 <-> GEOM:      BB06 Table 3 (SA); BK17 e-supp (PGA/PGV)
        - RANDOM   <-> GEOM:      BB06 Tables 2, 3
        - RotD50   <-> GEOM:      BK17 Table 2 col 2 + e-supp
        - Larger   <-> GEOM:      BK17 Table 2 col 5 + e-supp
        - RotD50   <-> GMRotI50:  BK17 Table 2 col 1 + e-supp
        - Larger   <-> GMRotI50:  BK17 Table 2 col 4 + e-supp
        - Larger   <-> RotD50:    BK17 Table 2 col 6 + e-supp
        - RotD100  <-> RotD50:    BK17 Table 2 col 3 + e-supp

        GSIMs whose native component has no direct ratio to the target
        (e.g. RANDOM <-> RotD50, RotD100 <-> GEOM) are logged and left
        unconverted.
        """
        conv = self.conv.get(gsim)
        if not conv:
            return
        for m, imt in enumerate(self.imts):
            me, si, _ta, _ph = mean_stds[:, m]
            imc_conversion.apply_in_place((me, si), conv[imt])

    @property
    def scenario(self):
        """
        True if scenario
        """
        return 'scenario' in self.oq.calculation_mode

    @property
    def Z(self):
        """
        :returns: the number of realizations associated to self
        """
        return sum(len(rlzs) for rlzs in self.gsims.values())

    def new_ctx(self, size):
        """
        :returns: a recarray of the given size full of zeros
        """
        return RecordBuilder(**self.defaultdict).zeros(size)

    def recarray(self, ctxs):
        """
        :params ctxs: a non-empty list of homogeneous contexts
        :returns: a recarray, possibly collapsed
        """
        assert ctxs
        dd = self.defaultdict.copy()
        if not hasattr(ctxs[0], 'probs_occur'):
            for ctx in ctxs:
                ctx.probs_occur = numpy.zeros(0)
            np = 0
        else:
            shps = [ctx.probs_occur.shape for ctx in ctxs]
            np = max(i[1] if len(i) > 1 else i[0] for i in shps)
        dd['probs_occur'] = numpy.zeros(np)
        C = sum(len(ctx) for ctx in ctxs)
        ra = RecordBuilder(**dd).zeros(C)
        start = 0
        for ctx in ctxs:
            if self.minimum_distance:
                for name in self.REQUIRES_DISTANCES:
                    array = ctx[name]
                    small_distances = array < self.minimum_distance
                    if small_distances.any():
                        array = numpy.array(array)  # make a copy first
                        array[small_distances] = self.minimum_distance
                        ctx[name] = array
            slc = slice(start, start + len(ctx))
            for par in dd:
                if par == 'rup_id':
                    val = getattr(ctx, par)
                else:
                    val = getattr(ctx, par, numpy.nan)
                if par == 'clon_clat':
                    ra['clon'][slc] = ctx.clon
                    ra['clat'][slc] = ctx.clat
                else:
                    getattr(ra, par)[slc] = val
            ra.sids[slc] = ctx.sids
            start = slc.stop
        return ra

    def get_ctx_params(self):
        """
        :returns: the interesting attributes of the context
        """
        params = {'occurrence_rate', 'sids', 'src_id',
                  'probs_occur', 'clon', 'clat', 'rrup'}
        params.update(self.REQUIRES_RUPTURE_PARAMETERS)
        for dparam in self.REQUIRES_DISTANCES:
            params.add(dparam + '_')
        return params

    def from_planar(self, rup, hdist, step, point='TC', toward_azimuth=90.,
                    direction='positive'):
        """
        :param rup:
            a BaseRupture instance with a PlanarSurface and site parameters

        :returns: a context array for the sites around the rupture
        """
        sitecol = SiteCollection.from_planar(
            rup, point='TC', toward_azimuth=toward_azimuth,
            direction=direction, hdist=hdist, step=step,
            req_site_params=self.REQUIRES_SITES_PARAMETERS)
        ctxs = list(self.genctxs([rup], sitecol, src_id=0))
        return self.recarray(ctxs)

    def from_srcs(self, srcs, sitecol, psdists=()):
        # used in disagg.disaggregation and in the calibration of the
        # pointsource_distance (with psdists)
        """
        :param srcs: a list of Source objects with consistent TOM
        :param sitecol: a SiteCollection instance
        :param psdists: if given, a sorted list of pointsource distances
        :returns: a context array or, if psdists is given, a dictionary
                  pointsource distance -> context array

        NB: the number of close sites is stored in the .nsites attribute
        of each source
        """
        ctxs = []
        bypsd = [[] for _ in psdists]  # contexts for each distance
        srcfilter = SourceFilter(sitecol, self.maximum_distance)
        for i, src in enumerate(srcs):
            if src.id == -1:  # not set yet
                src.id = i
            sites = srcfilter.get_close_sites(src)
            src.nsites = 0 if sites is None else len(sites)
            if sites is None:
                continue
            elif not psdists:
                ctxs.extend(self.get_ctxs(src, sites))
            elif getattr(src, 'location', None):  # point source
                # the contexts are shared between the distances
                self._init_sites(sites)
                for ks, ctx in genctxs_Pp(src, sites, self,
                                          self.collapse_precision, psdists):
                    for k in ks:
                        bypsd[k].append(ctx)
            else:  # the pointsource distance is irrelevant
                for ctx in self.get_ctxs(src, sites):
                    for lst in bypsd:
                        lst.append(ctx)
        if psdists:
            return {psd: concat(lst) for psd, lst in zip(psdists, bypsd)}
        return concat(ctxs)

    @staticmethod
    def _get_zbot(rup, msparam):
        """
        Bottom-edge depth; needed for width estimation in
        CampbellBozorgnia2014.
        """
        if msparam:
            return msparam['zbot']
        elif rup.surface and hasattr(rup, 'surfaces'):
            return rup.surface.zbot
        elif rup.surface:
            return rup.surface.mesh.depths.max()
        else:
            return rup.hypocenter.depth

    @staticmethod
    def _get_in_cshm(rup):
        """
        Whether the rupture intersects the CSHM polygon; used in the
        McVerry and Bradley GMPEs. This is really expensive.
        """
        if not rup.surface:
            return False
        lons = rup.surface.mesh.lons.flatten()
        lats = rup.surface.mesh.lats.flatten()
        points_in_polygon = (
            shapely.geometry.Point(lon, lat).within(cshm_polygon)
            for lon, lat in zip(lons, lats))
        return any(points_in_polygon)

    def _get_rup_param(self, rup, param, msparam):
        """
        :param rup: a rupture
        :param param: a rupture parameter name
        :param msparam: multi-fault section parameters, or None
        :returns: the value of the given rupture parameter
        """
        surface = rup.surface
        if param == 'mag':
            return numpy.round(rup.mag, 3)
        elif param == 'strike':
            return msparam['strike'] if msparam else surface.get_strike()
        elif param == 'dip':
            if msparam:
                return msparam['dip']
            dip = getattr(surface, 'original_dip', None)
            return dip if dip is not None else surface.get_dip()
        elif param == 'rake':
            return rup.rake
        elif param == 'ztor':
            return (msparam['ztor'] if msparam
                    else surface.get_top_edge_depth())
        elif param == 'width':
            return msparam['width'] if msparam else surface.get_width()
        elif param == 'zbot':
            return self._get_zbot(rup, msparam)
        elif param == 'length':
            # top rupture trace length (PFDHA); scalar per rupture
            return surface.get_tor_length() if surface else 0.0
        elif param == 'in_cshm':
            return self._get_in_cshm(rup)
        elif param == 'hypo_lon':
            return rup.hypocenter.longitude
        elif param == 'hypo_lat':
            return rup.hypocenter.latitude
        elif param == 'hypo_depth':
            return rup.hypocenter.depth
        elif param == 'is_aftershock':
            # Set to True later in RmapMaker for ruptures with a non-zero
            # delta_rate. Without delta_rates it stays False
            return False
        elif param == 'crjb':
            # Centroid Joyner-Boore distance between an aftershock rup and
            # its main shock. Can be provided from the delta_rates CSV
            return numpy.nan
        else:
            raise ValueError('%s requires unknown rupture parameter %r' %
                             (type(self).__name__, param))

    def get_rparams(self, rup):
        """
        :returns: a dictionary with the rupture parameters
        """
        msparam = rup.surface.msparam if self.dparam else None
        dic = {param: self._get_rup_param(rup, param, msparam)
               for param in self.REQUIRES_RUPTURE_PARAMETERS}
        dic['occurrence_rate'] = getattr(rup, 'occurrence_rate', numpy.nan)
        if hasattr(rup, 'temporal_occurrence_model'):
            if isinstance(rup.temporal_occurrence_model,
                          NegativeBinomialTOM):
                dic['probs_occur'] = (
                    rup.temporal_occurrence_model.get_pmf(
                        rup.occurrence_rate))
        elif hasattr(rup, 'probs_occur'):
            dic['probs_occur'] = rup.probs_occur

        return dic

    def genctxs(self, same_mag_rups, sites, src_id):
        """
        :params same_mag_rups: a list of ruptures
        :param sites: a (filtered) site collection
        :param src_id: source index
        :yields: a context array for each rupture
        """
        magdist = self.maximum_distance(same_mag_rups[0].mag)
        # positions of the sites in the multifault cache, which is built on
        # all the sites, while the sites can be a tile (see _collapse_by_mag)
        pos = None
        if self.dparam and len(sites) < len(self.dparam_sids):
            pos = numpy.searchsorted(self.dparam_sids, sites.sids)
        for rup in same_mag_rups:
            # NB: the monitor is entered once per rupture, since the
            # building of the contexts is the critical section; the
            # contexts are yielded outside the monitor, otherwise the time
            # spent by the caller (the PoE update) would be counted too.
            # Only the contexts of a single rupture are held in memory
            with self.ctx_mon:
                ctxs = list(self._genctx(rup, sites, src_id, magdist, pos))
            yield from ctxs

    def _genctx(self, rup, sites, src_id, magdist, pos=None):
        """
        :param rup: a rupture
        :param sites: a (filtered) site collection
        :param src_id: source index
        :param magdist: integration time, i.e. the maximum distance
        :param pos: positions of the sites in the multifault cache or None
        :yields: a context array for the given rupture
        """
        dparam = self.dparam
        if dparam:
            idx = slice(None) if pos is None else pos
            rrups = _get(rup.surface.surfaces, 'rrup', dparam, idx)
            rrup = numpy.min(rrups, axis=0)
        else:
            rrup = get_distances(rup, sites, 'rrup')
        mask = rrup <= magdist
        if not mask.any():
            return

        r_sites = sites.filter(mask)
        # to debug you can insert here
        # print(rup.surface.tor.get_tuw_df(r_sites))
        # import pdb; pdb.set_trace()

        ''' # sanity check
        true_rrup = rup.surface.get_min_distance(r_sites)
        numpy.testing.assert_allclose(true_rrup, rrup[mask])
        '''
        rparams = self.get_rparams(rup)
        ctx = self._make_ctx(rparams, r_sites, rrup, mask)
        dmask = mask if pos is None else pos[mask]  # for the cache

        params = self.REQUIRES_DISTANCES - {'rrup'}
        if self.fewsites or 'clon' in params or 'clat' in params:
            params.add('clon_clat')

        # compute tu only once
        if dparam and ('rx' in params or 'ry0' in params):
            tu = _get_tu(rup, dparam, dmask)
        else:
            tu = None
        for param in params - {'clon', 'clat'}:
            set_distances(ctx, rup, r_sites, param, dparam, dmask, tu)

        # PFD multi-fault reference-line metrics: fill only the methods
        # the configured PFD models declare (cmaker.pfd_methods); single
        # surfaces fall back to the canonical trace-based metrics
        for method in getattr(self, 'pfd_methods', ()):
            if method == 'segments':
                continue
            if rup.surface is not None and hasattr(
                    rup.surface, 'get_ref_metrics'):
                r_km, x_l, l_km = rup.surface.get_ref_metrics(
                    method, r_sites)
            else:
                r_km, x_l, l_km = ctx.rtor, ctx.x_l, ctx.length
            ctx['rtor_' + method] = r_km
            ctx['x_l_' + method] = x_l
            ctx['length_' + method] = l_km

        # Equivalent distances
        reqv_obj = (self.reqv.get(self.trt) if self.reqv else None)
        if reqv_obj and not rup.surface:  # PointRuptures have no surface
            reqv = reqv_obj.get(ctx.repi, rup.mag)
            if 'rjb' in self.REQUIRES_DISTANCES:
                ctx.rjb = reqv
            if 'rrup' in self.REQUIRES_DISTANCES:
                ctx.rrup = numpy.sqrt(reqv**2 + rup.hypocenter.depth**2)

        for name in r_sites.array.dtype.names:
            setattr(ctx, name, r_sites[name])

        ctx.src_id = src_id
        if src_id >= 0:
            ctx.rup_id = rup.rup_id
        yield ctx

    def _make_ctx(self, rparams, r_sites, rrup, mask):
        """
        :param rparams: a dictionary of rupture parameters
        :param r_sites: a (filtered) site collection
        :param rrup: rupture distances, one per site
        :param mask: boolean mask of the sites within the integration time
        :returns: a context recarray with shape (len(r_sites),)
        """
        dd = self.defaultdict.copy()
        try:
            po = rparams['probs_occur']
        except KeyError:
            dd['probs_occur'] = numpy.zeros(0)
        else:
            L = len(po) if len(po.shape) == 1 else po.shape[1]
            dd['probs_occur'] = numpy.zeros(L)
        ctx = RecordBuilder(**dd).zeros(len(r_sites))
        for par, val in rparams.items():
            ctx[par] = val

        ctx.rrup = rrup[mask]
        ctx.sids = r_sites.sids
        return ctx

    # this is called for non-point sources (or point sources in preclassical)
    def gen_contexts(self, rups_sites, src_id):
        """
        :yields: the old-style RuptureContexts generated by the source
        """
        for rups, sites in rups_sites:  # ruptures with the same magnitude
            yield from self.genctxs(rups, sites, src_id)

    def _collapse_by_mag(self, src, rups_sites, src_id, prec):
        # fraction of the (rupture, site) pairs giving a context, estimated
        # in preclassical (see estimate_weight), otherwise 1
        frac = getattr(src, 'ctx_frac', 1.)
        for rups, sites in rups_sites:  # ruptures with the same magnitude
            # the sites are split in tiles to avoid running out of memory for
            # HimalayanTrust in CHN, which has over 50,000 ruptures per mag;
            # since the work per rupture is repeated for each tile, the tiles
            # are sized on the expected contexts, not on all the pairs
            nctxs = frac * len(rups) * len(sites)
            ntiles = int(numpy.ceil(nctxs / COLLAPSE_PAIRS))
            for tile in sites.split_in_tiles(ntiles):
                ctxs = list(self.genctxs(rups, tile, src_id))
                if ctxs:  # otherwise no rupture is close to the sites
                    ctx = self.recarray(ctxs)
                    out = collapse_ctx(
                        ctx, self.REQUIRES_RUPTURE_PARAMETERS,
                        self.REQUIRES_DISTANCES, prec)
                    self.cfactor[1] += len(ctx) - len(out)  # removed
                    yield out

    def _build_dparam(self, src, sitecol):
        self.dparam_sids = sitecol.sids
        dparams = {'rjb', 'tuw'}
        if self.fewsites:
            dparams |= {'clon_clat'}
        for sec in src.get_sections(src.get_unique_idxs()):
            if (sec.idx, 'rrup') in self.dparam:
                continue
            self.dparam[sec.idx, 'rrup'] = get_dparam(sec, sitecol, 'rrup')
            for param in dparams:
                self.dparam[sec.idx, param] = get_dparam(sec, sitecol, param)
        self.source_mb += getsizeof(src) / TWO20

    # called before building the contexts for the given sites
    def _init_sites(self, sitecol):
        self.fewsites = len(sitecol.complete) <= self.max_sites_disagg
        if self.fewsites or self.REQUIRES_DISTANCES & CLOSEST_KEYS:
            self.defaultdict['clon'] = F64(0.)
            self.defaultdict['clat'] = F64(0.)

    def get_ctxs(self, src, sitecol, src_id=0, step=1):
        """
        :param src:
            a source object (already split) or a list of ruptures
        :param sitecol:
            a (filtered) SiteCollection
        :param src_id:
            integer source ID used where src is actually a list
        :param step:
            > 1 only in preclassical
        :returns:
            list of recarrays
        """
        self._init_sites(sitecol)
        if getattr(src, 'location', None):
            # collapse only in classical, as for the other sources
            prec = 0
            if step == 1 and src_id != -1:
                prec = self.collapse_precision
            return (ctx for _ks, ctx in genctxs_Pp(src, sitecol, self, prec))
        elif hasattr(src, 'source_id'):  # other source
            if src.code == b'F' and step == 1:
                with self.sec_mon:
                    self._build_dparam(src, sitecol)
            minmag = self.maximum_distance.x[0]
            maxmag = self.maximum_distance.x[-1]
            with self.ir_mon:
                allrups = list(src.iter_ruptures(
                    shift_hypo=self.shift_hypo, step=step))
                # used in estimate_weight to correct for the subsampling
                src.num_sampled = len(allrups)
                for i, rup in enumerate(allrups):
                    rup.rup_id = src.offset + i
                allrups = sorted([rup for rup in allrups
                                  if minmag <= rup.mag <= maxmag],
                                 key=bymag)
                if not allrups:
                    return iter([])
                # sorted by mag by construction
                u32mags = U32([rup.mag * 100 for rup in allrups])
                rups_sites = [(rups, sitecol) for rups in split_array(
                    numpy.array(allrups), u32mags)]
            src_id = src.id
        else:  # in event based we get a list with a single rupture
            rups_sites = [(src, sitecol)]
            src_id = -1
        prec = self.collapse_precision
        # the non-parametric sources (code N) have no occurrence rates
        if (prec and step == 1 and src_id != -1 and src.code != b'N'):
            return self._collapse_by_mag(src, rups_sites, src_id, prec)
        ctxs = self.gen_contexts(rups_sites, src_id)
        if len(rups_sites) == 1 and not self.minimum_distance:
            # fast lane for event based with no minimum_distance
            return ctxs
        return (self.recarray([c]) for c in ctxs)

    def get_occ_rates(self, ctxt):
        """
        :param ctxt: context array generated by this ContextMaker
        :returns: occurrence rates, possibly from probs_occur[0]
        """
        # thanks to split_by_tom we can assume ctx to be homogeneous
        if numpy.isfinite(ctxt[0].occurrence_rate):
            return ctxt.occurrence_rate
        else:
            probs = [rec.probs_occur[0] for rec in ctxt]
            return -numpy.log(probs) / self.investigation_time

    # not used by the engine, it is meant for notebooks
    def get_poes(self, srcs, sitecol, tom=None, rup_mutex={}):
        """
        :param srcs: a list of sources with the same TRT
        :param sitecol: a SiteCollection instance with N sites
        :returns: an array of PoEs of shape (N, L, G)
        """
        ctx = self.from_srcs(srcs, sitecol)
        return self.get_pmap(ctx, tom, rup_mutex).array

    def _gen_poes(self, ctx):
        # NB: by construction ctx.mag contains a single magnitude;
        # the GMPEs are up to 2x slower per row on very large arrays (they
        # become memory bound), so the contexts are processed in chunks,
        # as it is important for big CollapsedPointSources
        for start in range(0, len(ctx), MAX_CTX):
            stop = min(start + MAX_CTX, len(ctx))
            for poes, mea, sig, tau, slc in self._gen_chunk_poes(
                    ctx[start:stop]):
                yield (poes, mea, sig, tau,
                       slice(slc.start + start, slc.stop + start))

    def _gen_chunk_poes(self, ctx):
        (M, L1), G = self.loglevels.array.shape, len(self.gsims)

        # split large context arrays to avoid filling the CPU cache
        with self.gmf_mon:
            mean_stdt = self.get_mean_stds([ctx], split_by_mag=False)
        ll = self.loglevels.array
        n = len(ctx)
        # the regular gsims are computed with a single call to _set_poes_
        # per slice, the others with set_poes or get_poes_site
        regular = numpy.array([not self.oq.af and _is_regular(gsim)
                               for gsim in self.gsims])
        with self.poe_mon:
            # the tables of the PoE curves are built once per chunk
            tabs = (_build_tabs(mean_stdt, ll, self.phi_b, regular)
                    or _no_tabs(G, M))
            tmax = get_tmax(self.phi_b)
        for slc in split_in_slices(n, math.ceil(n / SLICE_ROWS)):
            with self.poe_mon:
                ns = slc.stop - slc.start
                buf = numpy.empty((G, ns, M * L1), F32)
                _set_poes_(mean_stdt, ll, self.phi_b, tmax, *tabs, regular,
                           slc.start, buf)
                for g, gsim in enumerate(self.gsims):
                    if regular[g]:
                        _zero_imts(gsim, self.imtls, L1, buf[g])
                        continue
                    ms = mean_stdt[:2, g, :, slc]
                    if self.oq.af:  # amplification method
                        buf[g] = get_poes_site(ms, self, ctx[slc])
                    else:  # special cases
                        buf[g] = 0.  # the mixture model sums to buf[g]
                        set_poes(gsim, ms, self, ctx, buf[g], slc)
                # poes of shape (n, L, G), as the consumers need; a view,
                # since a contiguous copy costs more than the strided access
                poes = buf.transpose(1, 2, 0)
            yield (poes,
                   mean_stdt[0, :, :, slc],
                   mean_stdt[1, :, :, slc],
                   mean_stdt[2, :, :, slc],
                   slc)
        #cs,ms,ps = ctx.nbytes/TWO20, mean_stdt.nbytes/TWO20, poes.nbytes/TWO20
        #print('C=%.1fM, mean_stds=%.1fM, poes=%.1fM, G=%d' % (cs, ms, ps, G))

    def gen_poes(self, ctx, dtype=F64):
        """
        :param ctx: a vectorized context (recarray) of size N
        :param dtype: the dtype of the yielded poes, F64 (default) or F32
        :yields: poes, mea_sig, ctxt with poes of shape (N, L, G)
        """
        ctx.mag = numpy.round(ctx.mag, 3)
        for mag in numpy.unique(ctx.mag):
            ctxt = ctx[ctx.mag == mag]
            self.cfactor[0] += len(ctxt)
            for poes, mea, sig, tau, slc in self._gen_poes(ctxt):
                # NB: the poes are computed in float32, so the float64 copy
                # has the same numbers; it is needed by the code doing numpy
                # arithmetic on the poes, which would be float32 otherwise
                # and lose precision (see the disagg/case_5 test)
                if dtype is F64:  # a C-contiguous copy
                    poes = poes.astype(F64, order='C')
                yield poes, mea, sig, tau, ctxt[slc]

    # called by get_rmap, also documented in the manual
    def get_pmap(self, ctx, tom=None, rup_mutex={}):
        """
        :param ctx: a context array
        :param tom: temporal occurrence model (default PoissonTom)
        :param rup_mutex: dictionary of weights (default empty)
        :returns: a MapArray
        """
        rup_indep = not rup_mutex
        sids = numpy.unique(ctx.sids)
        pmap = MapArray(sids, size(self.imtls), len(self.gsims)).fill(rup_indep)
        self.tom = tom or PoissonTOM(self.investigation_time)
        self.update(pmap, ctx, rup_mutex)
        return ~pmap if rup_indep else pmap

    def get_rmap(self, ctx, tom=None):
        """
        :param ctx: a context array
        :param tom: temporal occurrence model (default PoissonTom)
        :returns: a MapArray of rates of shape (N, L, G)

        NB: the rates are accumulated directly, without converting
        probabilities into rates
        """
        sids = numpy.unique(ctx.sids)
        rmap = MapArray(sids, size(self.imtls), len(self.gsims), rates=True)
        rmap.fill(0)
        self.tom = tom or PoissonTOM(self.investigation_time)
        self.update(rmap, ctx)
        return rmap

    def update(self, pmap, ctx, rup_mutex=None):
        """
        :param pmap: probability map to update
        :param ctx: a context array
        :param rup_mutex: dictionary (src_id, rup_id) -> weight
        """
        if self.collapse_precision and not rup_mutex and not self.cluster:
            groups = self._gsim_groups()
            if len(groups) > 1:
                self._update_by_group(pmap, ctx, groups)
                return
        # the independent ruptures use the float32 poes directly, since
        # update_pmap_r and update_pmap_i compute in float64 anyway
        dtype = F64 if rup_mutex or self.cluster else F32
        for poes, mea, sig, tau, ctxt in self.gen_poes(ctx, dtype):
            # ctxt contains an unique magnitude
            if rup_mutex:
                pmap.update_mutex(poes, ctxt, self.tom.time_span, rup_mutex)
            elif self.cluster:
                # in classical/case_35
                for poe, sidx in zip(poes, pmap.sidx[ctxt.sids]):
                    pmap.array[sidx] *= 1. - poe
            else:
                pmap.update_indep(poes, ctxt, self.tom.time_span)

    def _gsim_groups(self):
        # group the gsims requiring the same rupture parameters and
        # distances; returns a list of triples (gidxs, rparams, dparams)
        groups = {}
        for g, gsim in enumerate(self.gsims):
            key = (frozenset(gsim.REQUIRES_RUPTURE_PARAMETERS),
                   frozenset(gsim.REQUIRES_DISTANCES))
            groups.setdefault(key, []).append(g)
        return [(gidxs, key[0], key[1]) for key, gidxs in groups.items()]

    def _update_by_group(self, pmap, ctx, groups):
        # collapse the contexts once per group of gsims, using only the
        # parameters required by the group, so that the groups requiring
        # fewer parameters collapse more; then the poes of each group are
        # computed in a vectorized way and update the columns of the group
        G = len(self.gsims)
        after0 = self.cfactor[0]  # incremented by gen_poes for each group
        after = 0.  # average number of contexts per gsim after collapsing
        for gidxs, rparams, dparams in groups:
            cctx = collapse_ctx(ctx, rparams, dparams, self.collapse_precision)
            after += len(cctx) * len(gidxs) / G
            cm = self.copy(gsims=[self.gsims[g] for g in gidxs])
            for poes, _mea, _sig, _tau, ctxt in cm.gen_poes(cctx, F32):
                for k, g in enumerate(gidxs):
                    pmap.update_indep(poes[:, :, k:k+1], ctxt,
                                      self.tom.time_span, gslc=slice(g, g+1))
        self.cfactor[0] = after0 + after
        self.cfactor[1] += len(ctx) - after  # removed by collapsing

    # called by gen_poes and by the GmfComputer
    def get_mean_stds(self, ctxs, split_by_mag=True):
        """
        :param ctxs: a list of contexts with N=sum(len(ctx) for ctx in ctxs)
        :param split_by_mag: where to split by magnitude
        :returns: an array of shape (4, G, M, N) with mean and stddevs
        """
        N = sum(len(ctx) for ctx in ctxs)
        M = len(self.imts)
        G = len(self.gsims)
        if all(isinstance(ctx, numpy.recarray) for ctx in ctxs):
            # contexts already vectorized
            recarrays = ctxs
        elif all(isinstance(ctx, numpy.ndarray) for ctx in ctxs):
            recarrays = [concat(ctxs)]
        else:  # vectorize the contexts
            recarrays = [self.recarray(ctxs)]
        if split_by_mag:
            recarr = numpy.concatenate(
                recarrays, dtype=recarrays[0].dtype).view(numpy.recarray)
            recarrays = split_array(recarr, U32(numpy.round(recarr.mag*100)))
        out = numpy.empty((4, G, M, N))
        groups = {}
        for g, gsim in enumerate(self.gsims):
            if gsim.conditional and not gsim.from_mgmpe:
                url = ('https://docs.openquake.org/oq-engine/master/manual/'
                       'contributing/implementing-new-gsim.html')
                raise NotImplementedError(
                    f'{gsim} was not instantiated with a '
                    f'ModifiableGMPE, please read {url}')
            compute_adj = type(gsim).compute_adj
            apply_adj = type(gsim).apply_adj
            key = getattr(gsim, 'central_key', None)
            if key is None or compute_adj is None or apply_adj is None:
                out[:, g] = self.get_4MN(recarrays, gsim)
            else:
                group_key = (compute_adj, apply_adj, key)
                groups.setdefault(group_key, []).append((g, gsim))
        for (compute_adj, apply_adj, _), pairs in groups.items():
            self._compute_group(recarrays, pairs, out, compute_adj,
                                apply_adj)
        return out

    # Share the backbone and spatial lookups for one context slice at a time.
    def _compute_group(self, ctxs, g_gsim_pairs, out, compute_adj,
                       apply_adj):
        # Every branch has the same central_key, so use the first GSIM
        # to compute the shared result.
        first, backbone = g_gsim_pairs[0]
        names = adjustment_options(apply_adj)
        start = 0
        for ctx in ctxs:
            slc = slice(start, start + len(ctx))
            out_central = out[:, first, :, slc]
            out_central.fill(0)
            adj = compute_adj(backbone, ctx, self.imts, out_central)
            # Shift the first branch last since its slot holds the backbone.
            for g, gsim in reversed(g_gsim_pairs):
                branch = out[:, g, :, slc]
                if g != first:
                    branch[:] = out_central
                run_adjustment(gsim, ctx, self.imts, branch, adj,
                               apply_adj, names)
            start = slc.stop
        for g, gsim in g_gsim_pairs:
            self._check_conv(out[:, g], gsim)

    def get_4MN(self, ctxs, gsim):
        """
        Called by the GmfComputer
        """
        N = sum(len(ctx) for ctx in ctxs)
        M = len(self.imts)
        out = numpy.zeros((4, M, N))
        compute = gsim.__class__.compute
        start = 0
        for ctx in ctxs:
            slc = slice(start, start + len(ctx))
            compute(gsim, ctx, self.imts, *out[:, :, slc])
            start = slc.stop
        self._check_conv(out, gsim)
        return out

    # Check the stddevs and apply the horizontal component conversion.
    def _check_conv(self, out, gsim):
        if self.truncation_level not in (0, 1E-9, 99.) and (out[1] == 0.).any():
            raise ValueError('Total StdDev is zero for %s' % gsim)
        if self.conv:
            self.apply_horiz_comp_conv(out, gsim)

    # not used right now
    def get_att_curves(self, site, msr, mag, aratio=1., strike=0.,
                       dip=45., rake=-90):
        """
        :returns:
            4 attenuation curves mea, sig, tau, phi
            (up to 500 km from the site at steps of 5 km)
        """
        rup = rupture.get_planar(
            site, msr, mag, aratio, strike, dip, rake, self.trt)
        ctx = self.from_planar(rup, hdist=500, step=5)
        mea, sig, tau, phi = self.get_mean_stds([ctx])
        return (interp1d(ctx.rrup, mea),
                interp1d(ctx.rrup, sig),
                interp1d(ctx.rrup, tau),
                interp1d(ctx.rrup, phi))

    def estimate_weight(self, src, srcfilter):
        """
        :param src: a source object
        :param srcfilter: a SourceFilter instance
        :returns: an estimate of the CPU cost of processing the source
        """
        t0 = time.time()
        # NB: nsites is set in preclassical by a different criterion for
        # the point sources (distance to the location), so it must not be
        # removed: get_close_sites may return sites for a discarded source
        if src.nsites == 0:  # was discarded by the prefiltering
            return EPS
        sites = srcfilter.get_close_sites(src)
        if sites is None:
            # may happen for CollapsedPointSources
            return EPS
        src.nsites = len(sites)
        if src.bysrc_unc:
            # NB: the sources modified by the uncertainties are not
            # split here but in classical, after modifying them;
            # generating all their contexts now would be expensive and
            # useless. Since each source is processed once per set of
            # realizations with different uncertainties, the cost is
            # proportional to the number of sets
            C = src.num_ruptures * src.nsites * len(src.get_ts_sets())
        elif src.code in b'pP':  # no subsampling
            C = sum(len(ctx) for ctx in self.get_ctxs(src, sites))
        else:
            # the faults reduce the ruptures by about step ** 2, so about
            # 500 ruptures are sampled for the big ones (step > 5)
            step = max(5, int(numpy.sqrt(src.num_ruptures / 500)))
            C = sum(len(ctx) for ctx in self.get_ctxs(src, sites, step=step))
            # compensate the subsampling of the ruptures with the actual
            # ratio between all the ruptures and the sampled ones
            if C:  # then src.num_sampled > 0
                C *= src.num_ruptures / src.num_sampled
        src.dt = time.time() - t0
        if not C:
            return EPS
        N = len(srcfilter.sitecol.complete)
        src.nctxs = C * srcfilter.multiplier
        # used to size the tiles in _collapse_by_mag
        src.ctx_frac = min(C / (src.num_ruptures * src.nsites), 1.)
        # NB: a collapsed point source with thousands of ruptures and
        # a couple of surviving contexts is much more expensive than
        # its nctxs suggests. The number of pairs is the relevant
        # quantity, discounted by PAIR_COST
        pairs = src.num_ruptures * src.nsites * srcfilter.multiplier
        # generating the contexts of pointlike sources is fast
        fac = .333 if src.code in b'pPAM' else 1  # heuristic
        # the GSIMs of the group are evaluated on all the surviving
        # contexts, so their number multiplies the cost of the contexts
        weight = (fac * src.nctxs * len(self.gsims) +
                  pairs / PAIR_COST) / N
        if src.code in b'SC':
            # big fault ruptures are expensive, see mesh_factor; the split
            # sources have a single magnitude, so this is exact for them
            mags = [mag for mag, rate in src.get_annual_occurrence_rates()
                    if rate]
            weight *= numpy.mean([mesh_factor(src, mag) for mag in mags])
        return weight

    def set_weight(self, sources, srcfilter):
        """
        Set the weight attribute on each prefiltered source
        """
        if srcfilter.sitecol is None:
            for src in sources:
                src.weight = EPS
        else:
            for src in sources:
                src.weight = self.estimate_weight(src, srcfilter)

    def __repr__(self):
        rlzs = sum(len(rlzs) for rlzs in self.gsims.values())
        return f'<{self.__class__.__name__} {self.trt} {rlzs=}>'


# see contexts_tests.py for examples of collapse
# probs_occur = functools.reduce(combine_pmf, (r.probs_occur for r in rups))
def combine_pmf(o1, o2):
    """
    Combine probabilities of occurrence; used to collapse nonparametric
    ruptures.

    :param o1: probability distribution of length n1
    :param o2: probability distribution of length n2
    :returns: probability distribution of length n1 + n2 - 1

    >>> combine_pmf([.99, .01], [.98, .02])
    array([9.702e-01, 2.960e-02, 2.000e-04])
    """
    n1 = len(o1)
    n2 = len(o2)
    o = numpy.zeros(n1 + n2 - 1)
    for i in range(n1):
        for j in range(n2):
            o[i + j] += o1[i] * o2[j]
    return o


def _get_poes(mean_std, loglevels, phi_b):
    # returns a matrix of shape (N, L)
    N = mean_std.shape[2]  # shape (2, M, N)
    out = numpy.empty((N, loglevels.size), F32)  # shape (N, L)
    _set_poes(mean_std, loglevels, phi_b, out)
    return out


def set_poes(gsim, mean_std, cmaker, ctx, out, slc):
    """
    Calculate and return probabilities of exceedance (PoEs) of one or more
    intensity measure levels (IMLs) of one intensity measure type (IMT)
    for one or more pairs "site -- rupture".

    :param gsim:
        A GMPE instance
    :param mean_std:
        An array of shape (2, M, N) with mean and standard deviations
        for the sites and intensity measure types
    :param cmaker:
        The ContextMaker supplying the intensity levels and truncation
    :param ctx:
        A context array used by NSHMP2014 and AvgPoeGMPE
    :param out:
        An array of PoEs of shape (N, L) to be filled
    :param slc:
        The slice of context rows matching mean_std and out
    :raises ValueError:
        If truncation level is not ``None`` and neither non-negative
        float number, and if ``imts`` dictionary contain wrong or
        unsupported IMTs (see :attr:`DEFINED_FOR_INTENSITY_MEASURE_TYPES`).
    """
    loglevels = cmaker.loglevels.array
    phi_b = cmaker.phi_b
    _M, L1 = loglevels.shape
    if hasattr(gsim, 'weights_signs'):  # for nshmp_2014, case_72
        ctxt = ctx[slc]
        adj = nga_west2_epistemic_adjustment(ctxt['mag'], ctxt['rrup'])
        outs = []
        weights, signs = zip(*gsim.weights_signs)
        for s in signs:
            ms = numpy.array(mean_std)  # make a copy
            ms[0] += s * adj
            outs.append(_get_poes(ms, loglevels, phi_b))
        out[:] = numpy.average(outs, weights=weights, axis=0)
    elif hasattr(gsim, 'mixture_model'):
        for f, w in zip(gsim.mixture_model["factors"],
                        gsim.mixture_model["weights"]):
            mean_stdi = mean_std.copy()
            mean_stdi[1] *= f  # multiply stddev by factor
            out[:] += w * _get_poes(mean_stdi, loglevels, phi_b)
    elif hasattr(gsim, 'weights'):  # avg_poe_gmpe
        cm = copy.copy(cmaker)
        cm.poe_mon = Monitor()  # avoid double counts
        cm.gsims = gsim.gsims
        avgs = []
        for poes, _mea, _sig, _tau, _ctx in cm.gen_poes(ctx[slc]):
            # poes has shape N, L, G
            avgs.append(poes @ gsim.weights)
        out[:] = numpy.concatenate(avgs)
    else:  # regular case
        _set_poes(mean_std, loglevels, phi_b, out)
    _zero_imts(gsim, cmaker.imtls, L1, out)


# used in boore_atkinson_2008
def get_dists(ctx):
    """
    Extract the distance parameters from a context.

    :returns: a dictionary dist_name -> distances
    """
    return {par: dist for par, dist in vars(ctx).items()
            if par in KNOWN_DISTANCES}


# used in a few hazardlib tests, more or less replaces
# gsim.get_mean_and_stddevs(rctx, rctx, rctx, imt, stddev_types)
def mean_stds(rctx, gsim, imt, idx=[0, 1, 2, 3]):
    """
    :param rctx: a RuptureContext with site and distance information
    :param gsim: a GSIM instance
    :param imt: an IMT string
    :param idx: index (or list of indices) in the range 0..3 (default [0,1,2,3])
    :returns: array of shape N or (len(idx), N)
    """
    cmaker = simple_cmaker([gsim], [imt])
    ctx = cmaker.recarray([rctx])
    out = cmaker.get_mean_stds([ctx])
    return out[idx, 0, 0]


def get_mean_stds(gsim, ctx, imts, return_dicts=False, **kw):
    """
    :param gsim: a single GSIM or a a list of GSIMs
    :param ctx: a RuptureContext or a recarray of size N with same magnitude
    :param imts: a list of M IMT objects
    :param return_dicts: if True, returns 4 dictionaries keyed by IMT strings
    :param kw: additional keyword arguments
    :returns:
        an array of shape (4, M, N) obtained by applying the
        given GSIM, ctx amd imts, or an array of shape (G, 4, M, N)
    """
    single = hasattr(gsim, 'compute')
    kw['imtls'] = {imt.string: [0] for imt in imts}
    cmaker = ContextMaker('*', [gsim] if single else gsim, kw)
    out = cmaker.get_mean_stds([ctx], split_by_mag=False)  # (4, G, M, N)
    out = out[:, 0] if single else out
    if return_dicts:
        assert single
        return [{imt.string: out[o, m] for m, imt in enumerate(imts)}
                for o in range(4)]
    return out


# mock of a rupture used in the tests and in the SMT module of the OQ-MBTK
class RuptureContext:
    """
    Rupture calculation context for ground shaking intensity models.

    Instances of this class represent relevant features of a single rupture.
    Every GSIM class is required to declare what :attr:`rupture parameters
    <GroundShakingIntensityModel.REQUIRES_RUPTURE_PARAMETERS>` does it need.
    Only those required parameters are made available in a result context
    object.
    """
    src_id = 0
    rup_id = 0
    _slots_ = (
        'mag', 'strike', 'dip', 'rake', 'ztor', 'hypo_lon', 'hypo_lat',
        'hypo_depth', 'width', 'hypo_loc', 'length', 'src_id', 'rup_id')

    def __init__(self, param_pairs=()):
        for param, value in param_pairs:
            setattr(self, param, value)

    def size(self):
        """
        If the context is a multi rupture context, i.e. it contains an array
        of magnitudes and it refers to a single site, returns the size of
        the array, otherwise returns 1.
        """
        nsites = len(self.sids)
        if nsites == 1 and isinstance(self.mag, numpy.ndarray):
            return len(self.mag)
        return nsites

    # used in acme_2019
    def __len__(self):
        return len(self.sids)

    def __eq__(self, other):
        """
        Return True if ``other`` has same attributes with same values.
        """
        if isinstance(other, self.__class__):
            if self._slots_ == other._slots_:
                oks = []
                for s in self._slots_:
                    a, b = getattr(self, s, None), getattr(other, s, None)
                    if a is None and b is None:
                        ok = True
                    elif a is None and b is not None:
                        ok = False
                    elif a is not None and b is None:
                        ok = False
                    elif hasattr(a, 'shape') and hasattr(b, 'shape'):
                        if a.shape == b.shape:
                            ok = numpy.allclose(a, b)
                        else:
                            ok = False
                    else:
                        ok = a == b
                    oks.append(ok)
                return numpy.all(oks)
        return False
