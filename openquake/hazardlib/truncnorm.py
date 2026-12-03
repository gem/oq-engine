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

For each context row (a rupture-site pair), each GMPE and each IMT, the
GMPE gives the mean and the standard deviation of the logarithm of the
ground motion; get_poes computes, for each intensity measure level, the
probability that the ground motion exceeds it, i.e.
``truncnorm_sf((log(level) - mean) / std)``, where truncnorm_sf is the
survival function of the standard normal distribution truncated at
+-truncation_level. In a large classical calculation this is done billions
of times, so get_poes is, together with the GMPEs, the main hotspot of the
calculator, and we take extreme care in optimizing truncnorm_sf:

- the values beyond the truncation give exactly 0: since the levels are
  ascending, the loop on the levels stops at the first of them;
- the normal CDF is computed with a cubic Taylor expansion on a grid of
  step 1/64 instead of calling erf (see _truncnorm_sf_cubic);
- when sigma is the same for all the rows of a chunk, as for many GMPEs,
  the PoE curve as a function of the mean is tabulated once and the PoEs
  are interpolated from the table with cubic Hermite polynomials, which
  is several times faster (see build_tabs);
- the PoEs are float32 and they are computed by a single compiled
  function with fused loops (compute_poes), writing to C-contiguous
  arrays, so that the loop on the levels is vectorized.
"""
import math
import logging
import functools
import numpy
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


@compile("int64(float32[::1], float32[::1])")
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


# NB: the tables are numba typed lists of C-contiguous float32 arrays;
# the output must be C-contiguous too, so that the loop on the levels
# is vectorized
@compile("(float64[:,:,:,:], float64[:,:], float64, float64,"
         " ListType(float32[:,::1]), ListType(float32[:,::1]),"
         " float64[:,:], float64[:,:], boolean[:,:], boolean[:], int64,"
         " float32[:,:,::1])")
def compute_poes(mst, loglevels, phi_b, tmax, Ts, Ds, mu0, h, ok, regular,
                 start, out):
    """
    Fill the PoEs of the regular gsims for the rows start:start+n.

    :param mst: means and standard deviations of shape (2+, G, M, N)
    :param loglevels: intensity levels of shape (M, L1)
    :param phi_b: ndtr(truncation_level)
    :param tmax: get_tmax(phi_b)
    :param Ts, Ds, mu0, h, ok: tables, as returned by build_tabs or no_tabs
    :param regular: a boolean array of G flags (False gsims are skipped)
    :param start: index of the first row
    :param out: output array of shape (G, n, M * L1)
    """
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
    for g in range(G):
        if not regular[g]:
            continue
        for m in range(M):
            mL1 = m * L1
            # the tables are taken outside the loop on the rows, since
            # accessing a typed list is slow
            T = Ts[g * M + m]
            D = Ds[g * M + m]
            kmax = len(T) - 2  # so that k + 1 is a valid index
            for n in range(N):
                mea = mst[0, g, m, start + n]
                o = out[g, n, mL1:mL1 + L1]
                u = (mea - mu0[g, m]) / h[g, m]
                if ok[g, m] and 0. <= u <= kmax:  # NaN/inf means fail here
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
                    nl = _nonzero_levels(T[k + 1], D[k + 1])
                    for lvl in range(nl):
                        v = (h00 * T[k, lvl] + h10 * D[k, lvl] +
                             h01 * T[k + 1, lvl] + h11 * D[k + 1, lvl])
                        o[lvl] = min(max(v, F32_0), F32_1)
                    o[nl:] = 0.
                    continue
                # direct computation, also for the means outside the table
                std = mst[1, g, m, start + n]
                for lvl in range(L1):
                    x = (loglevels[m, lvl] - mea) / std
                    if x > tmax:
                        # the levels are ascending, so the PoEs of the
                        # following ones are zero too: fill them and stop
                        o[lvl:] = 0.
                        break
                    o[lvl] = _truncnorm_sf_cubic(phi_b, tmax, scale, x)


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
         " float32[:,::1], float32[:,::1])")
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
_NO_TABS = {}  # (G, M) -> placeholder for compute_poes, see no_tabs


def _typed(arrays):
    # a numba typed list of arrays
    lst = List()
    for arr in arrays:
        lst.append(arr)
    return lst


def no_tabs(G, M):
    """
    :returns: placeholder tables for compute_poes, all with ok=False
    """
    if (G, M) not in _NO_TABS:
        _NO_TABS[G, M] = (
            _typed([_NO_TAB] * (G * M)), _typed([_NO_TAB] * (G * M)),
            numpy.zeros((G, M), F64), numpy.ones((G, M), F64),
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
    logging.info('PoE tables cache: at most %.0f MB per core, up to %d tables',
                 mb, tables)


def build_tabs(mst, loglevels, phi_b, regular=None):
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
    mu0 = numpy.zeros((G, M), F64)
    h = numpy.ones((G, M), F64)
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


def set_poes(mean_std, loglevels, phi_b, out, tabs=None):
    """
    Fill the PoEs of a single gsim.

    :param mean_std: means and standard deviations of shape (2, M, N)
    :param loglevels: intensity levels of shape (M, L1)
    :param phi_b: ndtr(truncation_level)
    :param out: float32 array of shape (N, L) to fill
    :param tabs: tables as returned by build_tabs (None means direct)
    """
    if tabs is None:
        tabs = no_tabs(1, loglevels.shape[0])
    compute_poes(mean_std[:, None], loglevels, phi_b, get_tmax(phi_b),
               *tabs, _ONE_REGULAR, 0, out[None])


def get_poes(mean_std, loglevels, phi_b):
    """
    :param mean_std: means and standard deviations of shape (2, M, N)
    :param loglevels: intensity levels of shape (M, L1)
    :param phi_b: ndtr(truncation_level)
    :returns: a float32 matrix of PoEs of shape (N, L)
    """
    N = mean_std.shape[2]  # shape (2, M, N)
    out = numpy.empty((N, loglevels.size), F32)  # shape (N, L)
    set_poes(mean_std, loglevels, phi_b, out)
    return out
