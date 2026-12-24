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
"""
Survival function of the truncated normal distribution and computation of
the probabilities of exceedance (PoEs) of the intensity measure levels.

For each rupture-site pair, GMPE and IMT, the GMPE supplies a mean and a
standard deviation. The PoE at intensity level ``level`` is
``truncnorm_sf((log(level) - mean) / std)`` for IMTs in log units. This is
evaluated billions of times in a large classical calculation.

Direct computation scans the ascending levels and fills the remaining
PoEs with zeros once the standardized residual exceeds the cutoff. It
evaluates the normal CDF with a cubic Taylor expansion on a fixed grid
of residuals with step 1/64, falling back to ``erf`` when needed.

When a GMPE has the same positive sigma across the chunk for an IMT and
the cutoff is at least 3.5, ``build_tabs`` can tabulate the PoE as a
function of the mean. The grid step ``h`` is 0.05 times sigma. Each grid
row stores the PoE and ``h * dPoE/dmean`` for every level. It also stores
the number of levels before the zero tail. Cubic Hermite interpolation
uses the two neighboring rows and the active level count of the upper
row, since both rows are zero beyond that count. Interpolation smooths
the kink at the cutoff and can give small PoEs just beyond it.

When sigma is not constant, as in most of the modern GMPEs, the PoEs are
interpolated linearly from a single table of the truncated survival
function, by processing the levels of all the IMTs together (see
``_set_poes``). The same kernel computes in a single pass the weighted
averages of PoEs with modified means or sigmas (see ``get_mixture_poes``).

The process caches tables by the levels, sigma and truncation so that
later chunks can reuse them. The kernel gets an index for each GMPE and
IMT that has a table. It computes PoEs directly when the mean falls
outside the interpolation range, when the truncation is very narrow and
when some mean or sigma is not valid.
``compute_poes`` writes float32 PoEs to contiguous rows so the compiler
can vectorize the loop over levels.

GSIMs with NSHMP2014 mean adjustments, sigma mixtures or weighted PoE
mixtures require additional processing in ``contexts.computer.set_poes``. Site
amplification also uses a separate path. These GSIMs are excluded from
the batch processed by ``compute_poes``.
"""
import math
import functools
from typing import NamedTuple
import numpy
from numba import types
from numba.typed import List
from scipy.special import ndtri
from openquake.baselib.performance import compile
from openquake.hazardlib.stats import ndtr, SQRT05

# the dtypes follow a single rule: float64 for the inputs (means, stddevs
# and levels), for the scalars and for all the arithmetic, except the
# loop on the levels of the Hermite interpolation; float32 for the large
# arrays (tables and PoEs) and for that loop, which is the hottest one:
# it is vectorized with twice the lanes of float64 (~6% faster on the
# table path in a microbenchmark), while the error of the interpolation
# (~1e-7) is not affected; the direct computation stays in float64 since
# 1 - CDF(x) in float32 would lose the small PoEs of the tail (absolute
# error ~6e-8)
F32 = numpy.float32
F64 = numpy.float64


# survival function of the truncated normal distribution for a single
# value x; the values beyond tmax (see get_tmax) give exactly 0, so erf is
# not called for them; used by truncnorm_sf and as the cubic fallback
@compile("float64(float64, float64, float64)")
def _truncnorm_sf(phi_b, tmax, x):
    if x > tmax:
        return 0.
    # notation from http://en.wikipedia.org/wiki/Truncated_normal_distribution.
    # given that mu = 0 and sigma = 1, we have alpha = a and beta = b.
    # "CDF" in comments refers to cumulative distribution function
    # of non-truncated distribution with that mu and sigma values.
    # assume symmetric truncation, that is ``a = - truncation_level``
    # and ``b = + truncation_level``.
    # calculate Z as ``Z = CDF(b) - CDF(a)``, here we assume that
    # ``CDF(a) == CDF(- truncation_level) == 1 - CDF(b)``
    z = phi_b * 2. - 1.

    # calculate the result of survival function of ``values``,
    # and restrict it to the interval where probability is defined --
    # 0..1. here we use some transformations of the original formula
    # that is ``SF(x) = 1 - (CDF(x) - CDF(a)) / Z`` in order to minimize
    # number of arithmetic operations and function calls:
    # ``SF(x) = (Z - CDF(x) + CDF(a)) / Z``,
    # ``SF(x) = (CDF(b) - CDF(a) - CDF(x) + CDF(a)) / Z``,
    # ``SF(x) = (CDF(b) - CDF(x)) / Z``.
    p = (phi_b - .5 * (1. + math.erf(x * SQRT05))) / z
    return min(max(p, 0.), 1.)


# Cubic Taylor coefficients of the normal CDF on [-9, 9]. With 64
# intervals per unit, the nearest grid point is at most 1/128 away.
_CDF_GRID = 64
_CDF_LIMIT = 9
_CDF_OFFSET = _CDF_LIMIT * _CDF_GRID
_x = numpy.arange(-_CDF_OFFSET, _CDF_OFFSET + 1) / _CDF_GRID
_d = numpy.exp(-_x*_x/2) / numpy.sqrt(2*numpy.pi)
_CDF = numpy.column_stack((ndtr(_x), _d, -_x*_d/2, (_x*_x - 1)*_d/6))


@compile("float64(float64, float64, float64, float64)")
def _truncnorm_sf_cubic(phi_b, tmax, scale, x):
    # Scale zero selects the exact formula for narrow truncation.
    if x > tmax:
        return 0.
    if scale == 0. or not abs(x) <= _CDF_LIMIT:
        return _truncnorm_sf(phi_b, tmax, x)
    i = round(x * _CDF_GRID)
    dx = x - i / _CDF_GRID
    row = i + _CDF_OFFSET
    p = phi_b - _CDF[row, 0]
    d = _CDF[row, 1] + dx * (_CDF[row, 2] + dx * _CDF[row, 3])
    return min(max((p - dx*d) * scale, 0.), 1.)


@compile(["float64[:,:](float64, float64, float64[:,:])",
          "float64[:](float64, float64, float64[:])"])
def _truncnorm_sf_array(phi_b, tmax, values):
    out = numpy.empty(values.shape)
    flat = out.reshape(-1)
    for i, x in enumerate(values.flat):
        flat[i] = _truncnorm_sf(phi_b, tmax, x)
    return out


@functools.lru_cache()
def get_tmax(phi_b):
    """
    :param phi_b: ndtr(truncation_level)
    :returns: the value of x beyond which truncnorm_sf(phi_b, x) is 0
    """
    if phi_b < 1.:
        # the margin makes sure that ndtr(tmax) >= phi_b
        return ndtri(phi_b) + 1E-6
    elif phi_b == 1.:  # no truncation
        return 9.  # erf(9 * SQRT05) is exactly 1.
    return numpy.inf  # invalid phi_b, do not skip anything


def truncnorm_sf(phi_b, values):
    """
    Fast survival function for truncated normal distribution.
    Assumes zero mean, standard deviation equal to one and symmetric
    truncation. It is faster than using scipy.stats.truncnorm.sf.

    :param phi_b:
         ndtr(truncation_level); assume phi_b > .5
    :param values:
         Numpy array of values as input to a survival function for the given
         distribution.
    :returns:
         Numpy array of survival function results in a range between 0 and 1.
         For phi_b close to .5 returns a step function 1 1 1 1 .5 0 0 0 0 0.
    """
    return _truncnorm_sf_array(
        phi_b, get_tmax(phi_b), numpy.asarray(values, F64))


# this is the critical function for the performance of the classical calculator
# the performance is dominated by the CPU cache, i.e. large arrays are slow
# the only way to speedup is to reduce the maximum_distance, then the array
# will become shorter in the N dimension (number of affected sites), or to
# collapse the ruptures, then the survival function will be called fewer times;
# the loops are fused, i.e. no temporary arrays are allocated, and
# _truncnorm_sf_cubic skips evaluations beyond the zero-PoE cutoff;
# when a table of the PoE curve is available (see build_tabs) the PoEs
# of a row are interpolated from it instead, which is much faster
F32_0 = F32(0.)
F32_1 = F32(1.)


# In values and derivatives, row k is mean_start + k * mean_step and
# column l is the l-th ascending intensity level for one IMT. Each cell
# holds the PoE or mean_step times its derivative with respect to the mean.
# active_levels[k] counts the levels before both arrays become zero.
# The two arrays are C-contiguous float32.
# The output must be C-contiguous too, so the loop on levels is vectorized.
class _PoETable(NamedTuple):
    mean_start: types.float64
    mean_step: types.float64
    values: types.float32[:, ::1]
    derivatives: types.float32[:, ::1]
    active_levels: types.int32[::1]


_TABLE_TYPE = types.NamedTuple(
    tuple(_PoETable.__annotations__.values()), _PoETable)
_NO_TABLES = (List.empty_list(_TABLE_TYPE), numpy.empty((0, 0), numpy.int64))


# number of intervals per unit of the table used by _set_poes: with a linear
# interpolation the error on the PoEs is ~5E-7, dominated by the rounding to
# float32 of the standardized residuals, i.e. it corresponds to a change of
# the mean of ~1E-6 sigma
SF_RES = 512


@functools.lru_cache()
def _get_sf(phi_b):
    # returns the number of intervals per unit and a float32 table with
    # the truncated survival function in the range [-tmax, tmax]; the last
    # value is zero and it is repeated, so that k + 1 is a valid index
    if not .75 <= phi_b <= 1.:  # narrow truncation, use the exact formula
        return 0., numpy.zeros(2, F32)
    tmax = get_tmax(phi_b)
    K = math.ceil(2 * tmax * SF_RES)
    sf = truncnorm_sf(phi_b, numpy.linspace(-tmax, tmax, K + 1))
    return K / (2 * tmax), numpy.append(sf, 0.).astype(F32)


# NB: this is the critical kernel when the sigma is not constant and then
# there are no tables of the PoE curves (see build_tabs), as in most of the
# modern GMPEs. It works on all the levels of all the IMTs at once: doing it
# one IMT at the time is 2x slower, since the number of levels per IMT is
# small and not a multiple of the length of the SIMD registers. Contracting
# the operations (i.e. using FMA) gives a further 15%.
@compile("(float64[:, :, :], float64[:, :], float64, float64, float32[::1],"
         " float64[:, :], float64[:], float64[:], float32[:, ::1])",
         fastmath={'contract'})
def _set_poes(mean_std, loglevels, tmax, res, sf, shifts, factors, weights,
              out):
    # out[n] = sum_c weights[c] * SF((loglevels - mean[n] - shifts[c, n]) /
    #                                (factors[c] * std[n]))
    # with mean_std of shape (2, M, n), shifts of shape (C, n) and out
    # of shape (n, M * L1)
    M, L1 = loglevels.shape
    L = M * L1
    ll = loglevels.astype(F32)
    idxs = numpy.empty(L, numpy.int32)
    fracs = numpy.empty(L, F32)
    top = F32(len(sf) - 2)  # index of the last value, which is zero
    one = numpy.uint32(1)
    for n in range(len(out)):
        o = out[n]
        for c in range(len(weights)):
            for m in range(M):
                mul = res / (mean_std[1, m, n] * factors[c])
                add = tmax * res - (mean_std[0, m, n] + shifts[c, n]) * mul
                mul32 = F32(mul)
                add32 = F32(add)
                lls = ll[m]
                idx = idxs[m*L1:m*L1 + L1]
                frac = fracs[m*L1:m*L1 + L1]
                for lvl in range(L1):
                    y = lls[lvl] * mul32 + add32
                    # NB: with this order NaNs go to 0, so k is always valid
                    y = y if y > F32_0 else F32_0
                    y = y if y < top else top
                    k = numpy.int32(y)
                    idx[lvl] = k
                    frac[lvl] = y - F32(k)
            w = F32(weights[c])
            if c == 0:
                for lvl in range(L):
                    k = numpy.uint32(idxs[lvl])  # unsigned => no wraparound
                    a = sf[k]
                    o[lvl] = w * (a + fracs[lvl] * (sf[k + one] - a))
            else:
                for lvl in range(L):
                    k = numpy.uint32(idxs[lvl])
                    a = sf[k]
                    o[lvl] += w * (a + fracs[lvl] * (sf[k + one] - a))


@compile("boolean(float64[:, :, :])")
def _is_valid(mean_std):
    # True if all the means are finite and all the sigmas positive and finite
    _, M, N = mean_std.shape
    ok = True
    for m in range(M):
        for n in range(N):
            ok &= (abs(mean_std[0, m, n]) < numpy.inf) & (
                0. < mean_std[1, m, n] < numpy.inf)
    return ok


def get_mixture_poes(mean_std, loglevels, phi_b, weights, shifts=None,
                     factors=None, out=None):
    """
    Compute a weighted average of PoEs with modified means and/or sigmas

    :param mean_std: means and standard deviations of shape (2, M, N)
    :param loglevels: intensity levels of shape (M, L1)
    :param phi_b: ndtr(truncation_level)
    :param weights: the weights of the C components
    :param shifts: array of shape (C, N) to add to the means (default 0)
    :param factors: C factors multiplying the sigmas (default 1)
    :param out: optional float32 array of shape (N, L) to fill
    :returns: a float32 matrix of PoEs of shape (N, L)
    """
    C, N = len(weights), mean_std.shape[2]
    if shifts is None:
        shifts = numpy.zeros((C, N))
    if factors is None:
        factors = numpy.ones(C)
    if out is None:
        out = numpy.empty((N, loglevels.size), F32)
    res, sf = _get_sf(phi_b)
    if res and _is_valid(mean_std):
        _set_poes(mean_std, loglevels, get_tmax(phi_b), res, sf,
                  numpy.asarray(shifts, F64), numpy.asarray(factors, F64),
                  numpy.asarray(weights, F64), out)
        return out
    tot = numpy.zeros((N, loglevels.size))
    for w, shift, factor in zip(weights, shifts, factors):
        ms = numpy.array(mean_std[:2])  # make a copy
        ms[0] += shift
        ms[1] *= factor
        tot += w * get_poes(ms, loglevels, phi_b)
    out[:] = tot
    return out


# The typed list contains one entry per eligible GMPE-IMT pair, at most
# G * M entries. Multiple entries may reference the same cached table.
@compile(types.void(
    types.float64[:, :, :, :], types.float64[:, :], types.float64,
    types.float64, types.float64, types.float32[::1],
    types.ListType(_TABLE_TYPE), types.int64[:, :],
    types.boolean[:], types.int64, types.float32[:, :, ::1]))
def _compute_poes(mean_stds, loglevels, phi_b, tmax, res, sf, tables, indices,
                  regular, start, out):
    # the levels of a row are contiguous, so the loop on them is vectorized;
    # NB: the function is long, but splitting it loses performance: moving
    # the interpolation and the direct computation of a row into two helper
    # functions (commit ca85ce346b, reverted) made get_poes 11% slower on a
    # single core and 22% slower on a calculation with the EUR model, even
    # with inline='always' and passing indices instead of array views;
    # probably the helpers prevent numba/LLVM from proving that the rows
    # are contiguous and not aliased, so the loops on the levels are not
    # vectorized as well; keep everything inside the same function
    M, L1 = loglevels.shape
    G, N = out.shape[:2]
    scale = 1. / (2*phi_b - 1) if .75 <= phi_b <= 1. else 0.
    has_tables = indices.size > 0
    one = numpy.ones(1)
    shifts = numpy.zeros((1, N))
    if numpy.isnan(loglevels).any():
        res = 0.  # the direct computation propagates the NaNs
    for g in range(G):
        if not regular[g]:
            continue
        if res and not (has_tables and (indices[g] >= 0).all()):
            ms = mean_stds[:2, g, :, start:start + N]
            if _is_valid(ms):  # the usual case with a variable sigma
                _set_poes(ms, loglevels, tmax, res, sf, shifts, one, one,
                          out[g])
                continue
        for m in range(M):
            mL1 = m * L1
            # the tables are taken outside the loop on the rows, since
            # accessing a typed list is slow
            idx = indices[g, m] if has_tables else -1
            kmax = -1
            if idx >= 0:
                tab = tables[idx]
                mu0, h = tab.mean_start, tab.mean_step
                T, D = tab.values, tab.derivatives
                active = tab.active_levels
                kmax = len(T) - 2  # so that k + 1 is a valid index
            for n in range(N):
                mea = mean_stds[0, g, m, start + n]
                o = out[g, n, mL1:mL1 + L1]
                u = (mea - mu0) / h if kmax >= 0 else -1.
                if 0. <= u <= kmax:  # NaN/inf means fail here
                    # cubic Hermite interpolation of the tabulated curve,
                    # with float32 coefficients to vectorize in float32
                    k = int(u)
                    f = u - k
                    f2 = f * f
                    f3 = f2 * f
                    h00 = F32(2*f3 - 3*f2 + 1)
                    h10 = F32(f3 - 2*f2 + f)
                    h01 = F32(-2*f3 + 3*f2)
                    h11 = F32(f3 - f2)
                    # Both table rows are zero past this many levels.
                    nl = active[k + 1]
                    for lvl in range(nl):
                        v = (h00 * T[k, lvl] + h10 * D[k, lvl] +
                             h01 * T[k + 1, lvl] + h11 * D[k + 1, lvl])
                        # Float32 bounds keep this loop in single precision.
                        o[lvl] = min(max(v, F32_0), F32_1)
                    o[nl:] = 0.
                    continue
                # direct computation, also for the means outside the table
                std = mean_stds[1, g, m, start + n]
                for lvl in range(L1):
                    x = (loglevels[m, lvl] - mea) / std
                    if x > tmax:
                        # the levels are ascending, so the PoEs of the
                        # following ones are zero too: fill them and stop
                        o[lvl:] = 0.
                        break
                    o[lvl] = _truncnorm_sf_cubic(phi_b, tmax, scale, x)


def compute_poes(mean_stds, loglevels, phi_b, tmax, tables, indices, regular,
                 start, out):
    """
    Fill the PoEs of the regular gsims for the rows start:start+n.

    GSIMs with ``weights_signs``, ``mixture_model`` or ``weights`` require
    additional processing and are not regular. Site amplification also
    excludes GSIMs from this kernel.

    :param mean_stds: means and standard deviations of shape (2+, G, M, N)
    :param loglevels: intensity levels of shape (M, L1)
    :param phi_b: ndtr(truncation_level)
    :param tmax: get_tmax(phi_b)
    :param tables, indices: the tables and index array returned by build_tabs
    :param regular: a boolean array of G flags (False gsims are skipped)
    :param start: index of the first row
    :param out: output array of shape (G, n, M * L1)
    """
    _compute_poes(mean_stds, loglevels, phi_b, tmax, *_get_sf(phi_b),
                  tables, indices, regular, start, out)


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
         " float32[:,::1], float32[:,::1], int32[::1])")
def _build_tab_(ll, sigma, mu0, h, phi_b, tmax, T, D, active):
    # T[k, l] = S((ll[l] - mu_k) / sigma) for mu_k = mu0 + k * h, while
    # D[k, l] = h * dT/dmu (zero beyond the truncation) is the derivative
    # used by the Hermite interpolation
    scale = 1. / (2*phi_b - 1) if .75 <= phi_b <= 1. else 0.
    z = 2*phi_b - 1
    for k in range(len(T)):
        mu = mu0 + k * h
        active[k] = len(ll)
        for lvl in range(len(ll)):
            x = (ll[lvl] - mu) / sigma
            if x > tmax:
                # The levels are ascending, so both arrays have a zero tail.
                T[k, lvl:] = 0.
                D[k, lvl:] = 0.
                active[k] = lvl
                break
            T[k, lvl] = _truncnorm_sf_cubic(phi_b, tmax, scale, x)
            if -tmax <= x:
                D[k, lvl] = h * math.exp(-x*x/2) / SQRT2PI / z / sigma
            else:
                D[k, lvl] = 0.


# cache of the tables of the PoE curves, shared by all the chunks of a
# process: (loglevels, sigma, phi_b) -> _PoETable; it is emptied
# when it uses more than MAX_TAB_BYTES; since a table depends only on its
# key, the PoEs do not depend on the chunks computed before
TAB_CACHE = {}
MAX_TAB_BYTES = 200 * 2**20  # max memory of the cache per process (core)
TAB_CACHE_BYTES = [0]  # bytes used by the cache, a list to be mutable


def _get_tab(ll, sigma, phi_b, tmax):
    # The table covers the means where the PoE curve is not constant,
    # i.e. from ll[0] - tmax * sigma to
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
    active = numpy.empty(K, numpy.int32)
    _build_tab_(ll, sigma, mu0, h, phi_b, tmax, T, D, active)
    tab = TAB_CACHE[key] = _PoETable(mu0, h, T, D, active)
    TAB_CACHE_BYTES[0] += T.nbytes + D.nbytes + active.nbytes
    return tab


def build_tabs(mean_stds, loglevels, phi_b, regular=None):
    """
    :param mean_stds: means and standard deviations of shape (2+, G, M, N)
    :param loglevels: intensity levels of shape (M, L1)
    :param phi_b: ndtr(truncation_level)
    :param regular: if given, a boolean array of G flags (no table for
        the gsims with a False flag)
    :returns: a typed list of tables and a (G, M) array of table indices,
        both empty when there are no tables. An index of -1 indicates
        direct computation; tables require finite level bounds and constant
        positive sigma.
    """
    tmax = get_tmax(phi_b)
    if not TAB_MIN_TMAX <= tmax < numpy.inf:
        return _NO_TABLES
    sig = mean_stds[1, :, :, 0]
    # A zero intensity level becomes -inf and cannot bound a mean grid.
    finite = numpy.isfinite(loglevels[:, [0, -1]]).all(axis=1)
    ok = (mean_stds[1] == sig[:, :, None]).all(axis=2) & (sig > 0) & finite
    if regular is not None:
        ok &= regular[:, None]
    if not ok.any():
        return _NO_TABLES
    tables = List.empty_list(_TABLE_TYPE)
    indices = numpy.full(ok.shape, -1, numpy.int64)
    for idx, (g, m) in enumerate(numpy.argwhere(ok)):
        tables.append(_get_tab(loglevels[m], sig[g, m], phi_b, tmax))
        indices[g, m] = idx
    return tables, indices


# Enable the only GSIM when get_poes calls the batched kernel.
_SINGLE_GSIM_MASK = numpy.array([True])


# The only production caller is contexts.computer.set_poes, for NSHMP2014 mean
# adjustments, sigma mixtures and its regular-GSIM fallback. Regular GSIMs
# normally use compute_poes directly in batches.
def get_poes(mean_std, loglevels, phi_b, out=None, tabs=None):
    """
    Compute the PoEs of a single gsim.

    :param mean_std: means and standard deviations of shape (2, M, N)
    :param loglevels: intensity levels of shape (M, L1)
    :param phi_b: ndtr(truncation_level)
    :param out: optional float32 array of shape (N, L) to fill
    :param tabs: tables as returned by build_tabs (None means direct)
    :returns: a float32 matrix of PoEs of shape (N, L)
    """
    if out is None:
        out = numpy.empty((mean_std.shape[2], loglevels.size), F32)
    if tabs is None:
        tabs = _NO_TABLES
    compute_poes(mean_std[:, None], loglevels, phi_b, get_tmax(phi_b),
                 *tabs, _SINGLE_GSIM_MASK, 0, out[None])
    return out
