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
# along with OpenQuake.  If not, see <http://www.gnu.org/licenses/>.
"""
Collapse the magnitudes of the point sources.

The hazard of a point source at a site is a sum over its magnitudes::

  sum_m rate[m] * PoE[level, gsim | m, distance, site params]

The PoEs depend smoothly on the magnitude, so the sum over many closely
spaced magnitudes (say 28, from 4.05 to 6.75) can be replaced with a sum
over few of them (say 7), with modified rates, like in a quadrature formula.
The magnitudes and the rates are chosen by fitting the PoEs of the actual
GSIMs for a sample of distances and sites (empirical cubature), so the hinge
magnitudes of the GSIMs need no special treatment. The new rates are never
negative and the maximum relative error in the fit is under control.
"""
import copy
import numpy
from scipy.optimize import nnls
from openquake.hazardlib.site import SiteCollection

MIN_MAGS = 6  # do not collapse sources with fewer magnitudes
DISTANCES = numpy.array(  # km
    [1., 4., 8., 14., 22., 33., 48., 70., 100., 145., 210., 290., 400., 600.])
NUM_VS30 = 4  # number of sites sampled from the site collection
MAX_LEVELS = 60  # number of (IMT, level) pairs used in the fit
MAX_FEATURES = 6000  # rows of the matrix used in the fit
MIN_RATE = 1E-6  # smaller exceedance rates per year are ignored in the fit


def _sample_sites(sitecol, src, maxdist):
    # NUM_VS30 sites with different vs30 moved at increasing distances from
    # the source along a line
    arr = sitecol.array
    key = arr['vs30'] if 'vs30' in arr.dtype.names else arr['sids']
    idxs = numpy.argsort(key, kind='stable')[
        numpy.linspace(0, len(arr) - 1, NUM_VS30).round().astype(int)]
    dists = DISTANCES[DISTANCES < maxdist]
    new = numpy.repeat(arr[numpy.unique(idxs)], len(dists))
    points = [src.location.point_at(dist, 0, 20.) for dist in dists]
    n = len(new) // len(dists)
    new['lon'] = numpy.tile([p.longitude for p in points], n)
    new['lat'] = numpy.tile([p.latitude for p in points], n)
    new['sids'] = numpy.arange(len(new))
    sites = SiteCollection.from_(new)
    sites.make_complete()
    return sites


def _calc_poes(src, sites, cmaker):
    # array of shape (M, F) with the PoEs of the mean rupture of each
    # magnitude, being F the number of features, i.e. of combinations (site,
    # level, gsim), a random sample if there are more than MAX_FEATURES
    cm = copy.copy(cmaker)
    cm.cfactor = numpy.zeros_like(cmaker.cfactor)  # do not touch the counters
    cm.collapse_precision = 0
    # NB: with a distance threshold depending on the magnitude the PoEs would
    # not be smooth, so all the sites are considered far
    src = copy.copy(src)
    src.count_nogrid = False
    src.get_psdist = lambda *args: -1.
    mags = numpy.array([mag for mag, _ in src.get_annual_occurrence_rates()])
    step = max(cm.imtls.size // MAX_LEVELS, 1)
    out = numpy.zeros((len(mags), len(sites),
                       len(range(0, cm.imtls.size, step)), len(cm.gsims)),
                      numpy.float32)
    ctx = cm.from_srcs([src], sites)
    for poes, _mea, _sig, _tau, ctxt in cm.gen_poes(ctx):
        # index of the closest magnitude
        m = numpy.abs(ctxt.mag[:, None] - mags).argmin(axis=1)
        out[m, ctxt.sids] = poes[:, ::step]
    out = out.reshape(len(mags), -1)
    F = out.shape[1]
    if F > MAX_FEATURES:
        rng = numpy.random.default_rng(42)
        out = out[:, rng.choice(F, MAX_FEATURES, replace=False)]
    return out


def get_poes_by_mag(srcs, sitecol, cmaker):
    """
    :returns: a dictionary key -> {magnitude: PoEs}, where the key depends
              on the depth and the mechanism of the source
    """
    minmag = cmaker.maximum_distance.x[0]
    maxmag = cmaker.maximum_distance.x[-1]
    # for each key take the sources covering all the magnitudes
    todo = {}
    for src in srcs:
        mags = {_round(mag) for mag, _ in src.get_annual_occurrence_rates()
                if minmag <= mag <= maxmag}
        if len(mags) >= MIN_MAGS:
            todo.setdefault(_key(src), []).append((len(mags), mags, src))
    dic = {}
    for key, triples in todo.items():
        triples.sort(key=lambda t: -t[0])
        dic[key] = {}
        for _, mags, src in triples:
            if not mags <= set(dic[key]):
                sites = _sample_sites(
                    sitecol, src, cmaker.maximum_distance.y[-1])
                poes = _calc_poes(src, sites, cmaker)
                for (mag, _), row in zip(
                        src.get_annual_occurrence_rates(), poes):
                    dic[key].setdefault(_round(mag), row)
    return dic


def _round(mag):
    return round(float(mag), 3)


def cubature(poes, rates, tol):
    """
    :param poes: array of shape (F, M)
    :param rates: occurrence rates for M magnitudes
    :param tol: tolerance on the relative error of the exceedance rates
    :returns: M nonnegative rates, most of them zero

    Greedy algorithm: add the magnitude reducing the residual the most until
    the maximum error is below the tolerance.
    """
    arr = poes * rates
    tot = arr.sum(axis=1)
    ok = tot > min(MIN_RATE, tot.max() * 1E-3)
    if not ok.any():
        return rates
    arr = arr[ok] / tot[ok, None]  # relative contributions of the magnitudes
    M = len(rates)
    # reduce to a problem with M+1 equations
    R = numpy.linalg.qr(
        numpy.column_stack([arr, numpy.ones(len(arr))]), mode='r')
    mat, rhs = R[:, :M], R[:, M]
    weights = numpy.zeros(M)
    idxs = []
    for _ in range(2 * M):  # an index can be removed, then added again
        gain = mat.T @ (rhs - mat @ weights)
        gain[idxs] = -numpy.inf
        idxs.append(int(gain.argmax()))
        sol, _res = nnls(mat[:, idxs], rhs)
        weights[:] = 0
        weights[idxs] = sol
        idxs = [i for i, w in zip(idxs, sol) if w > 0]
        if numpy.abs(arr @ weights - 1.).max() <= tol:
            return weights * rates
    return rates  # not converged, do not collapse


# the PoEs are shared between the sources with similar depths and mechanism
def _key(src):
    hdd = src.hypocenter_distribution.data
    npd = src.nodal_plane_distribution.data
    dep = sum(w * d for w, d in hdd)
    dip = sum(w * np.dip for w, np in npd)
    return (round(dep / 10.), round(npd[0][1].rake / 45.), round(dip / 15.),
            str(src.magnitude_scaling_relationship))


def collapse_mags(srcs, poes, cmaker, tol):
    """
    Set the attribute .mag_rates (a dictionary magnitude -> modified rate)
    on the given point sources, when it is possible to reduce the magnitudes.

    :param srcs: point sources, possibly collapsed
    :param poes: dictionary returned by get_poes_by_mag
    :param cmaker: a ContextMaker instance
    :param tol: tolerance on the relative error of the exceedance rates
    """
    minmag = cmaker.maximum_distance.x[0]
    maxmag = cmaker.maximum_distance.x[-1]
    fits = {}
    for src in srcs:
        pairs = [(mag, rate) for mag, rate in src.get_annual_occurrence_rates()
                 if minmag <= mag <= maxmag and rate > 0]
        if (len(pairs) < MIN_MAGS or
                hasattr(src.temporal_occurrence_model, 'get_pmf')):
            continue
        rates = numpy.array([rate for _, rate in pairs])
        dic = poes[_key(src)]
        # the sources with the same MFD, except for a factor, are fitted once
        mags = tuple(_round(mag) for mag, _ in pairs)
        fkey = (_key(src), mags, tuple((rates / rates.sum()).round(7)))
        if fkey not in fits:
            arr = numpy.array([dic[mag] for mag in mags]).T
            fits[fkey] = cubature(arr, rates, tol) / rates
        new = fits[fkey] * rates
        if (new > 0).sum() < len(pairs):
            src.mag_rates = {mag: rate for (mag, _), rate in zip(pairs, new)
                             if rate > 0}
