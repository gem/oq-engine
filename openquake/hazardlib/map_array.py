# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (c) 2016-2026 GEM Foundation
#
# OpenQuake is free software: you can redistribute it and/or modify it
# under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# OpenQuake is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with OpenQuake.  If not, see <http://www.gnu.org/licenses/>.

import copy
import math
import numpy
import pandas
import numba
from openquake.baselib.general import cached_property, humansize
from openquake.baselib.performance import compile
from openquake.hazardlib.tom import get_pnes, PoissonTOM
from openquake.hazardlib.contexts.collapse import collapse_ctx
from openquake.hazardlib.contexts.computer import gen_poes, gen_poes_by_mag
from openquake.hazardlib.hazard_maps import (
    EPSILON as EPSILON, compute_hazard_maps, compute_hmaps as compute_hmaps,
    get_mean_curve as get_mean_curve, check_hmaps as check_hmaps,
    get_lvl as get_lvl, get_poe_from_mean_curve as get_poe_from_mean_curve)

U16 = numpy.uint16
U32 = numpy.uint32
F32 = numpy.float32
F64 = numpy.float64
BYTES_PER_FLOAT = 8
TWO20 = 2 ** 20  # 1 MB
TWO24 = 2 ** 24
rates_dt = numpy.dtype([('sid', U32), ('lid', U16), ('gid', U32),
                        ('rate', F32)])


@compile("(float64[:, :], float64[:], uint32[:])")
def combine_probs(array, other, rlzs):
    for li in range(len(array)):
        for ri in rlzs:
            if other[li] != 0.:
                array[li, ri] = (
                    1. - (1. - array[li, ri]) * (1. - other[li]))


def gen_chunks(sids, num_chunks):
    """
    :yields: chunkno, mask
    """
    if num_chunks == 1:
        yield 0, slice(None)
    else:
        idxs = sids % num_chunks  # indices in the range 0..num_chunks-1
        idx = numpy.unique(idxs)
        if len(idx) == 1:  # there is a single chunk
            yield idx[0], slice(None)
        else:
            for i in idx:
                ok = idxs == i
                if ok.any():
                    yield i, ok


def size(imtls):
    """
    :returns: size of the dictionary of arrays imtls
    """
    imls = imtls[next(iter(imtls))]
    return len(imls) * len(imtls)


def make_hmaps(pmaps, imtls, poes):
    """
    Compute the hazard maps associated to the passed probability maps.

    :param pmaps: a list of Pmaps of shape (N, M, L1)
    :param imtls: DictArray with M intensity measure types
    :param poes: P PoEs where to compute the maps
    :returns: a list of Pmaps with size (N, M, P)
    """
    M, P = len(imtls), len(poes)
    hmaps = []
    for pmap in pmaps:
        hmap = MapArray(pmaps[0].sids, M, P).fill(0)
        compute_hmaps(pmap.array, imtls, poes, out=hmap.array)
        hmaps.append(hmap)
    return hmaps


def get_pmap(cmaker, ctx, tom=None, rup_mutex={}):
    """
    :param ctx: a context array
    :param tom: temporal occurrence model (default PoissonTom)
    :param rup_mutex: dictionary of weights (default empty)
    :returns: a MapArray
    """
    rup_indep = not rup_mutex
    sids = numpy.unique(ctx.sids)
    pmap = MapArray(
        sids, size(cmaker.imtls), len(cmaker.gsims)).fill(rup_indep)
    cmaker.tom = tom or PoissonTOM(cmaker.investigation_time)
    pmap.update(cmaker, ctx, rup_mutex)
    return ~pmap if rup_indep else pmap


def get_rmap(cmaker, ctx, tom=None):
    """
    :param ctx: a context array
    :param tom: temporal occurrence model (default PoissonTom)
    :returns: a MapArray of rates of shape (N, L, G)

    NB: the rates are accumulated directly, without converting
    probabilities into rates
    """
    sids = numpy.unique(ctx.sids)
    rmap = MapArray(sids, size(cmaker.imtls), len(cmaker.gsims),
                    rates=True)
    rmap.fill(0)
    cmaker.tom = tom or PoissonTOM(cmaker.investigation_time)
    rmap.update(cmaker, ctx)
    return rmap


def _gsim_groups(cmaker):
    # group the gsims requiring the same rupture parameters and
    # distances; returns a list of triples (gidxs, rparams, dparams)
    groups = {}
    for g, gsim in enumerate(cmaker.gsims):
        key = (frozenset(gsim.REQUIRES_RUPTURE_PARAMETERS),
               frozenset(gsim.REQUIRES_DISTANCES))
        groups.setdefault(key, []).append(g)
    return [(gidxs, key[0], key[1]) for key, gidxs in groups.items()]


def _update_by_group(pmap, cmaker, ctx, groups):
    # collapse the contexts once per group of gsims, using only the
    # parameters required by the group, so that the groups requiring
    # fewer parameters collapse more; then the poes of each group are
    # computed in a vectorized way and update the columns of the group
    G = len(cmaker.gsims)
    after0 = cmaker.cfactor[0]  # incremented by gen_poes for each group
    after = 0.  # average number of contexts per gsim after collapsing
    for gidxs, rparams, dparams in groups:
        cctx = collapse_ctx(ctx, rparams, dparams, cmaker.collapse_precision)
        after += len(cctx) * len(gidxs) / G
        cm = copy.copy(cmaker)
        cm.gsims = [cmaker.gsims[g] for g in gidxs]
        for poes, _mea, _sig, _tau, ctxt in gen_poes(cm, cctx, F32):
            with cmaker.upd_mon:
                for k, g in enumerate(gidxs):
                    pmap.update_indep(poes[:, :, k:k+1], ctxt,
                                      cmaker.tom.time_span,
                                      gslc=slice(g, g+1))
    cmaker.cfactor[0] = after0 + after
    cmaker.cfactor[1] += len(ctx) - after  # removed by collapsing


# ############################# probability maps ##############################

t = numba.types
sig_i = t.void(t.float32[:, :, :],                     # pmap
               t.float64[:, :, :],                     # poes
               t.float64[:],                           # rates
               t.float64[:, :],                        # probs_occur
               t.uint32[:],                            # sids
               t.float64)                              # itime

# the same with float32 poes, which are promoted to float64 in the loops
sig_i32 = t.void(t.float32[:, :, :], t.float32[:, :, :], t.float64[:],
                 t.float64[:, :], t.uint32[:], t.float64)

sig_m = t.void(t.float32[:, :, :],                     # pmap
               t.float64[:, :, :],                     # poes
               t.float64[:],                           # rates
               t.float64[:, :],                        # probs_occur
               t.float64[:],                           # weights
               t.uint32[:],                            # sids
               t.float64)                              # itime


# NB: the parametric ruptures are managed with scalar loops over the
# levels and the gsims, contiguous in memory, to avoid allocating
# temporary arrays for each rupture; this is 4x faster
@compile([sig_i, sig_i32])
def update_pmap_i(arr, poes, rates, probs_occur, sidxs, itime):
    _N, L, G = arr.shape
    for poe, rate, probs, sidx in zip(poes, rates, probs_occur, sidxs):
        if len(probs) == 0:
            for lvl in range(L):
                for g in range(G):
                    arr[sidx, lvl, g] *= math.exp(-rate * poe[lvl, g] * itime)
        else:  # nonparametric rupture
            for g in range(G):
                # get_pnes requires float64 poes
                arr[sidx, :, g] *= get_pnes(
                    rate, probs, poe[:, g].astype(numpy.float64), itime)


@compile([sig_i, sig_i32])
def update_pmap_r(arr, poes, rates, probs_occur, sidxs, itime):
    _N, L, G = arr.shape
    for poe, rate, probs, sidx in zip(poes, rates, probs_occur, sidxs):
        if len(probs) == 0:
            for lvl in range(L):
                for g in range(G):
                    arr[sidx, lvl, g] += rate * poe[lvl, g] * itime
        else:  # nonparametric rupture
            for g in range(G):
                arr[sidx, :, g] += - numpy.log(get_pnes(
                    rate, probs, poe[:, g].astype(numpy.float64), itime))


# NB: this is the critical kernel for the classical calculator: the levels
# are contiguous both in the rates and in the PoEs, so the inner loop is
# vectorized; skipping the zero PoEs is slower because of the branches.
# The weights are in float64, so the only rounding to float32 is in the sum
@compile("(float32[:, :, ::1], float32[:, :, ::1], float64[:], uint32[:],"
         " int64)")
def update_rates(ratesNGL, poesGnL, weights, sidxs, g0):
    # ratesNGL[sidxs[n], g0 + g] += poesGnL[g, n] * weights[n]
    G, n, L = poesGnL.shape
    for i in range(n):
        sidx = sidxs[i]
        weight = weights[i]
        for g in range(G):
            for lvl in range(L):
                ratesNGL[sidx, g0 + g, lvl] += poesGnL[g, i, lvl] * weight


def _sort_by_mag_sid(ctx):
    # Sort the contexts by magnitude (rounded to 3 digits) and site, so that
    # each magnitude is a slice and the rates of a site are updated by
    # consecutive rows, i.e. they stay in the CPU cache.
    # Returns the sorted contexts and the limits of the slices
    ctx.mag = numpy.round(ctx.mag, 3)  # as in gen_poes
    mags, inv = numpy.unique(ctx.mag, return_inverse=True)
    key = inv.astype(numpy.uint64) << numpy.uint64(32) | ctx.sids
    counts = numpy.bincount(inv, minlength=len(mags))
    stops = numpy.cumsum(counts)
    return ctx[numpy.argsort(key, kind='stable')], zip(stops - counts, stops)


@compile(sig_m)
def update_pmap_m(arr, poes, rates, probs_occur, weights, sidxs, itime):
    _N, _L, G = arr.shape
    for poe, rate, probs, w, sidx in zip(
            poes, rates, probs_occur, weights, sidxs):
        for g in range(G):
            arr[sidx, :, g] += (1. - get_pnes(
                rate, probs, poe[:, g], itime)) * w


def fix_probs_occur(probs_occur):
    """
    Try to convert object arrays into regular arrays
    """
    if probs_occur.dtype.name == 'object':
        n = len(probs_occur)
        p = len(probs_occur[0])
        po = numpy.zeros((n, p))
        for p, probs in enumerate(probs_occur):
            po[p] = probs_occur[p]
        return po
    return probs_occur


class MapArray(object):
    """
    Thin wrapper over a 3D-array of probabilities.
    """
    def __init__(self, sids, shape_y, shape_z, rates=False):
        self.sids = sids
        self.shape = (len(sids), shape_y, shape_z)
        self.rates = rates

    @cached_property
    def sidx(self):
        """
        :returns: an array of length N site_id -> index
        """
        idxs = numpy.zeros(self.sids.max() + 1, numpy.uint32)
        for idx, sid in enumerate(self.sids):
            idxs[sid] = idx
        return idxs

    @property
    def size_mb(self):
        return self.array.nbytes / TWO20
            
    def new(self, arr):
        new = copy.copy(self)
        new.array = arr
        return new

    def split(self):
        """
        :yields: G MapArrays of shape (N, L, 1)
        """
        _N, L, G = self.shape
        for g in range(G):
            new = self.__class__(self.sids, L, 1).new(self.array[:, :, [g]])
            new.gids = [g]
            yield new

    def fill(self, value):
        """
        :param value: a scalar probability

        Fill the MapArray underlying array with the given scalar
        and build the .sidx array
        """
        assert 0 <= value <= 1, value
        # the shape is (N, L, G), but the levels are contiguous in memory, as
        # in the PoEs, so that update_rates can be vectorized
        N, L, G = self.shape
        self.array = numpy.empty((N, G, L), F32).transpose(0, 2, 1)
        self.array.fill(value)
        return self

    def reshape(self, N, M, P):
        """
        :returns: a new Pmap associated to a reshaped array
        """
        return self.new(self.array.reshape(N, M, P))

    # used in calc/disagg_test.py
    def expand(self, full_lt, trt_rlzs):
        """
        Convert a MapArray with shape (N, L, Gt) into a MapArray
        with shape (N, L, R): works only for rates
        """
        N, L, Gt = self.array.shape
        assert Gt == len(trt_rlzs), (Gt, len(trt_rlzs))
        R = full_lt.get_num_paths()
        out = MapArray(range(N), L, R).fill(0., F32)
        for g, trs in enumerate(trt_rlzs):
            for sid in range(N):
                for rlz in trs % TWO24:
                    out.array[sid, :, rlz] += self.array[sid, :, g]
                # NB: for probabilities use
                # combine_probs(out.array[sid], self.array[sid, :, g], rlzs)
        return out

    # used in calc_hazard_curves
    def convert(self, imtls, nsites, idx=0):
        """
        Convert a probability map into a composite array of length `nsites`
        and dtype `imtls.dt`.

        :param imtls:
            DictArray instance
        :param nsites:
            the total number of sites
        :param idx:
            index on the z-axis (default 0)
        """
        curves = numpy.zeros(nsites, imtls.dt)
        for imt in curves.dtype.names:
            curves[imt][self.sids] = self.array[:, imtls(imt), idx]
        return curves

    def to_rates(self, itime=1.):
        """
        Convert into a map of rates unless the map already contains rates
        """
        if self.rates:
            return self
        pnes = self.array
        # Physically, an extremely small intensity measure level can have an
        # extremely large probability of exceedence,however that probability
        # cannot be exactly 1 unless the level is exactly 0. Numerically,
        # the PoE can be 1 and this give issues when calculating the damage:
        # there is a log(0) in scientific.annual_frequency_of_exceedence.
        # Here we solve the issue by replacing the unphysical probabilities
        # 1 with .9999999999999999 (the float64 closest to 1).
        pnes[pnes == 0.] = 1.11E-16
        return self.new(-numpy.log(pnes) / itime)

    def to_array(self, gid):
        """
        Assuming self contains an array of rates,
        returns a composite array with fields sid, lid, gid, rate
        """
        outs = []
        for i, g in enumerate(gid):
            rates = to_rates(self.array, self.sids, g, i, 0)
            outs.append(rates)
        return numpy.concatenate(outs, dtype=rates_dt)

    def interp4D(self, imtls, poes):
        """
        :param imtls: a dictionary imt->imls with M items
        :param poes: a list of P PoEs
        :returns: an array of shape (N, M, P, Z)
        """
        poes3 = self.array
        N, _L, Z = poes3.shape
        M = len(imtls)
        P = len(poes)
        L1 = len(imtls[next(iter(imtls))])
        hmap4 = numpy.zeros((N, M, P, Z))
        for m, imt in enumerate(imtls):
            slc = slice(m*L1, m*L1 + L1)
            for z in range(Z):
                hmap4[:, m, :, z] = compute_hazard_maps(
                    poes3[:, slc, z], imtls[imt], poes)
        return hmap4

    # dangerous since it changes the shape by removing sites
    def remove_zeros(self):
        ok = self.array.sum(axis=(1, 2)) > 0
        new = self.__class__(
            self.sids[ok], self.shape[1], self.shape[2], self.rates)
        new.array = self.array[ok]
        return new

    # used in classical_risk from CSV
    def to_dframe(self):
        """
        :returns: a DataFrame with fields sid, gid, lid, poe
        """
        G = self.array.shape[2]
        arr = self.to_rates().to_array(numpy.arange(G))
        return pandas.DataFrame({name: arr[name] for name in arr.dtype.names})

    def update(self, cmaker, ctx, rup_mutex=None):
        """
        :param cmaker: context maker supplying GSIMs and occurrence model
        :param ctx: a context array
        :param rup_mutex: dictionary (src_id, rup_id) -> weight
        """
        if cmaker.collapse_precision and not rup_mutex and not cmaker.cluster:
            groups = _gsim_groups(cmaker)
            if len(groups) > 1:
                _update_by_group(self, cmaker, ctx, groups)
                return
        if (self.rates and not rup_mutex and not cmaker.cluster and
                ctx.probs_occur.shape[1:] == (0,)):
            self._update_poisson(cmaker, ctx)
            return
        # Independent ruptures accept float32 PoEs: parametric arithmetic uses
        # float64 rates, and nonparametric PoEs are converted before get_pnes.
        dtype = F64 if rup_mutex or cmaker.cluster else F32
        for poes, _mea, _sig, _tau, ctxt in gen_poes(cmaker, ctx, dtype):
            # ctxt contains an unique magnitude
            if rup_mutex:
                self.update_mutex(poes, ctxt, cmaker.tom.time_span, rup_mutex)
            elif cmaker.cluster:
                # in classical/case_35
                for poe, sidx in zip(poes, self.sidx[ctxt.sids]):
                    self.array[sidx] *= 1. - poe
            else:
                with cmaker.upd_mon:
                    self.update_indep(poes, ctxt, cmaker.tom.time_span)

    # fast lane for the rates of parametric ruptures, i.e. the usual case
    def _update_poisson(self, cmaker, ctx):
        with cmaker.upd_mon:
            ctx, slices = _sort_by_mag_sid(ctx)
            # read the record fields only once, since it is slow
            sidxs = self.sidx[ctx.sids]
            weights = ctx.occurrence_rate * cmaker.tom.time_span
            ratesNGL = self.array.transpose(0, 2, 1)
        for start, stop in slices:  # one magnitude at the time
            cmaker.cfactor[0] += stop - start
            for poes, _mea, _sig, _tau, slc in gen_poes_by_mag(
                    cmaker, ctx[start:stop]):
                with cmaker.upd_mon:
                    s = slice(start + slc.start, start + slc.stop)
                    update_rates(ratesNGL, poes.transpose(2, 0, 1),
                                 weights[s], sidxs[s], 0)

    def update_indep(self, poes, ctxt, itime, rates=None, gslc=slice(None)):
        """
        Update probabilities for independent ruptures; if `gslc` is given,
        only the gsims in that slice are updated
        """
        if rates is None:
            rates = ctxt.occurrence_rate
        self._update_indep_arrays(poes, rates, ctxt.probs_occur,
                                  ctxt.sids, itime, gslc)

    def _update_indep_arrays(self, poes, rates, probs_occur, sids, itime,
                             gslc=slice(None)):
        # like update_indep, but taking the plain arrays of the fields
        # (faster, since numpy record field access is slow)
        sidxs = self.sidx[sids]
        if self.rates and probs_occur.shape[1:] == (0,):  # parametric
            ratesNGL = self.array.transpose(0, 2, 1)
            poesGnL = poes.transpose(2, 0, 1)
            if (ratesNGL.flags.c_contiguous and poesGnL.flags.c_contiguous
                    and poes.dtype == F32):
                update_rates(ratesNGL, poesGnL, rates * itime, sidxs,
                             gslc.start or 0)
                return
        arr = self.array[:, :, gslc]  # a view
        if self.rates:
            update_pmap_r(arr, poes, rates, probs_occur, sidxs, itime)
        else:
            update_pmap_i(arr, poes, rates, probs_occur, sidxs, itime)

    def update_mutex(self, poes, ctxt, itime, mutex_weight):
        """
        Update probabilities for mutex ruptures
        """
        rates = ctxt.occurrence_rate
        probs_occur = fix_probs_occur(ctxt.probs_occur)
        sidxs = self.sidx[ctxt.sids]
        weights = numpy.array([
            mutex_weight[src_id, rup_id]
            for src_id, rup_id in zip(ctxt.src_id, ctxt.rup_id)])
        update_pmap_m(self.array, poes, rates, probs_occur, weights,
                      sidxs, itime)

    def __add__(self, other):
        return self.new(self.array + other.array)

    def __truediv__(self, other):
        return self.new(self.array / other)

    def __invert__(self):
        return self.new(1. - self.array)

    def __pow__(self, n):
        return self.new(self.array ** n)

    def __iadd__(self, other):
        # used in calc.mean_rates
        sidx = self.sidx[other.sids]
        G = other.array.shape[2]  # NLG
        for i, g in enumerate(other.gid):
            iadd(self.array[:, :, g], other.array[:, :, i % G], sidx)
        # assume .gid and .wei are consistent
        if hasattr(other, 'gid'):
            self.gid = other.gid
        if hasattr(other, 'wei'):
            self.wei = other.wei
        return self

    def __toh5__(self):
        N, Y, Z = self.shape
        return self.array, dict(sids=self.sids, shape_y=Y, shape_z=Z,
                                rates=self.rates)

    def __fromh5__(self, array, attrs):
        self.sids = attrs['sids']
        self.shape = len(self.sids), attrs['shape_y'], attrs['shape_z']
        self.rates = attrs['rates']
        self.array = array

    def __repr__(self):
        tup = self.shape + (humansize(self.array.nbytes),)
        return f'<{self.__class__.__name__}(%d, %d, %d)[%s]>' % tup


@compile("(float32[:, :], float32[:, :], uint32[:])")
def iadd(arr, array, sidx):
    for i, sid in enumerate(sidx):
        arr[sid] += array[i]



# NB: numba-compiling here is nearly useless in terms of performance
@compile("(float32[:,:,:], uint32[:], int64, int64, int64)")
def to_rates(ratesNLG, sids, g, i, level0):
    """
    :param ratesNLG: an array of shape (N, L, G)
    :param sids: an array of site IDs
    :param g: an integer representing a GSIM index
    :param i: an index in the range 0..G-1
    :param level0: level offset
    """
    ratesNL = ratesNLG[:, :, i].copy()
    N, L = ratesNL.shape
    assert N == len(sids), (N, len(sids))
    out = numpy.zeros(N * L, rates_dt)
    n = 0
    for s, sid in enumerate(sids):
        for lid, rate in enumerate(ratesNL[s]):
            out[n]['sid'] = sid
            out[n]['lid'] = level0 + lid
            out[n]['gid'] = g
            out[n]['rate'] = rate
            n += 1
    return out[out['rate'] > 0]


@compile(["void(float32[:, :, ::1], float32[:, :, :], uint32[:], uint32[:])",
          "void(float32[:, :, ::1], float64[:, :, :], uint32[:], uint32[:])"])
def add_rates(acc, arr, sidx, gidx):
    # acc[sidx[n], lvl, gidx[i]] += arr[n, lvl, i], used in RateMap.__iadd__
    N, L, G = arr.shape
    for n in range(N):
        a = acc[sidx[n]]
        for lvl in range(L):
            for i in range(G):
                a[lvl, gidx[i]] += arr[n, lvl, i]


class RateMap:
    """
    A kind of MapArray specifically for rates
    """
    sidx = MapArray.sidx
    size_mb = MapArray.size_mb
    __repr__ = MapArray.__repr__
    level0 = 0

    def __init__(self, sids, L, gids):
        self.sids = sids
        self.shape = len(sids), L, len(gids)
        self.array = numpy.zeros(self.shape, F32)
        self.gdic = {g: j for j, g in enumerate(gids)}

    def __iadd__(self, other):
        # NB: called in the master for each result of the classical tasks,
        # so it must be fast; numpy fancy indexing was 10x slower
        sidx = self.sidx[other.sids]  # uint32 indices
        gidx = numpy.array([self.gdic[g] for g in other.gid], U32)
        add_rates(self.array, other.array, sidx, gidx)
        return self

    def to_array(self, g):
        """
        Assuming self contains an array of rates,
        returns a composite array with fields sid, lid, gid, rate
        """
        return to_rates(self.array, self.sids, g, self.gdic[g], self.level0)

    def split(self, L1):
        """
        Split in M = L / L1 RateMaps, one for each IMT
        """
        assert self.shape[1] % L1 == 0, "L != L1 * M"
        out = []
        for lvl in range(0, self.shape[1], L1):
            new = object.__new__(self.__class__)
            new.sids = self.sids
            new.shape = len(self.sids), L1, len(self.gdic)
            new.array = self.array[:, lvl:lvl+L1, :]
            new.gdic = self.gdic
            new.level0 = lvl
            out.append(new)
        return out
