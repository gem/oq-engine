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
evaluated billions of times in a large classical calculation, therefore
``get_poes`` interpolates linearly a single small table of the survival
function, depending only on the truncation level. The exact formula is used
only when some value is not valid (NaNs, zero sigmas) or without uncertainty
(truncation level zero).

The same kernel computes in a single pass the weighted averages of PoEs with
modified means (NSHMP2014) or sigmas (sigma mixture models).
"""
import math
import functools
import numpy
from scipy.special import ndtri
from openquake.baselib.performance import compile
from openquake.hazardlib.stats import SQRT05

F32 = numpy.float32
F64 = numpy.float64


# survival function of the truncated normal distribution for a single
# value x; the values beyond tmax (see get_tmax) give exactly 0, so erf is
# not called for them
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


# number of intervals per unit of the table used by _set_poes: with a linear
# interpolation the error on the PoEs is ~5E-7, dominated by the rounding to
# float32 of the standardized residuals, i.e. it corresponds to a change of
# the mean of ~1E-6 sigma
SF_RES = 512
F32_0 = F32(0.)


@functools.lru_cache()
def _get_sf(phi_b):
    # returns the number of intervals per unit and a float32 table with
    # the truncated survival function in the range [-tmax, tmax]; the last
    # value is zero and it is repeated, so that k + 1 is a valid index
    tmax = get_tmax(phi_b)
    K = math.ceil(2 * tmax * SF_RES)
    sf = truncnorm_sf(phi_b, numpy.linspace(-tmax, tmax, K + 1))
    return K / (2 * tmax), numpy.append(sf, 0.).astype(F32)


# NB: this is the critical kernel for the performance of the classical
# calculator, which is dominated by the CPU cache, i.e. large arrays are slow:
# the only way to speedup is to reduce the number of contexts.
# It works on all the levels of all the IMTs at once: doing it
# one IMT at the time is 2x slower, since the number of levels per IMT is
# small and not a multiple of the length of the SIMD registers. Contracting
# the operations (i.e. using FMA) gives a further 15%.
# The table, the PoEs and the loops on the levels are in float32, to use
# twice the lanes of float64, everything else is in float64.
@compile("(float64[:, :, :], float64[:, :], float64, float64, float32[::1],"
         " float64[:, :], float64[:], float64[:], float32[:, ::1])",
         fastmath={'contract'})
def _set_poes(mean_std, loglevels, tmax, res, sf, shifts, factors, weights,
              out):
    # out[n] = sum_c weights[c] * SF((loglevels - mean[n] - shifts[c, n]) /
    #                                (factors[c] * std[n]))
    # with mean_std of shape (2, M, n), shifts of shape (C, n) and out
    # of shape (n, M * L1); there are two steps for each row and component:
    #
    # 1. convert the levels into positions in the table. The residual
    #    x = (level - mean) / std has position y = (x + tmax) * res, being
    #    res the number of intervals per unit; y is linear in the level, i.e.
    #    y = level * mul + add, with a single division per IMT. The
    #    integer part of y is the index of the interval, the rest is the
    #    fraction. Positions before the table (PoE=1) or after it (PoE=0) are
    #    moved to the first or last value, so there are no branches
    # 2. interpolate linearly, sf[k] + frac * (sf[k + 1] - sf[k]), with a
    #    flat loop on the levels of all the IMTs; the first component
    #    initializes the PoEs, the others are added to it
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
            for m in range(M):  # step 1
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
            w = F32(weights[c])  # step 2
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


@compile("boolean(float64[:, :, :], float64[:, :])")
def _is_valid(mean_std, loglevels):
    # True if there are no NaNs, all the means are finite and all the
    # sigmas are positive and finite
    _, M, N = mean_std.shape
    ok = not numpy.isnan(loglevels).any()
    for m in range(M):
        for n in range(N):
            ok &= (abs(mean_std[0, m, n]) < numpy.inf) & (
                0. < mean_std[1, m, n] < numpy.inf)
    return ok


def get_poes(mean_std, loglevels, phi_b, weights=(1.,), shifts=None,
             factors=None, out=None):
    """
    Compute the PoEs of a single gsim or, if there are several weights, the
    weighted average of the PoEs with modified means and/or sigmas.

    :param mean_std: means and standard deviations of shape (2, M, N)
    :param loglevels: intensity levels of shape (M, L1)
    :param phi_b: ndtr(truncation_level)
    :param weights: the weights of the C components (default a single one)
    :param shifts: array of shape (C, N) to add to the means (default 0)
    :param factors: C factors multiplying the sigmas (default 1)
    :param out: optional float32 array of shape (N, L) to fill
    :returns: a float32 matrix of PoEs of shape (N, L)
    """
    C, N = len(weights), mean_std.shape[2]
    weights = numpy.array(weights, F64)
    shifts = numpy.zeros((C, N)) if shifts is None else shifts
    factors = numpy.ones(C) if factors is None else numpy.array(factors, F64)
    if out is None:
        out = numpy.empty((N, loglevels.size), F32)
    if .5 < phi_b <= 1. and _is_valid(mean_std, loglevels):
        res, sf = _get_sf(phi_b)
        _set_poes(mean_std, loglevels, get_tmax(phi_b), res, sf, shifts,
                  factors, weights, out)
        return out

    # exact formula, slow
    out[:] = 0.
    ll = loglevels[:, None]  # shape (M, 1, L1)
    for w, shift, factor in zip(weights, shifts, factors):
        mean = (mean_std[0] + shift)[:, :, None]
        std = (mean_std[1] * factor)[:, :, None]
        with numpy.errstate(divide='ignore', invalid='ignore'):
            x = (ll - mean) / std  # shape (M, N, L1)
        x = x.transpose(1, 0, 2).reshape(N, -1)
        out += (w * truncnorm_sf(phi_b, x)).astype(F32)
    return out
