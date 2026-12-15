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

"""Interpolate hazard curves and check hazard maps."""

import logging
import warnings

import numpy


def get_mean_curve(dstore, imt, site_id=0):
    """
    Extract the mean hazard curve from the datastore for the first site.
    """
    if 'hcurves-stats' in dstore:  # shape (N, S, M, L1)
        arr = dstore.sel('hcurves-stats', stat='mean', imt=imt)
    else:  # there is only 1 realization
        arr = dstore.sel('hcurves-rlzs', rlz_id=0, imt=imt)
    return arr[site_id, 0, 0]


def get_poe_from_mean_curve(dstore, imt, iml, site_id=0):
    """
    Extract the poe corresponding to the given iml by looking at the mean
    curve for the given imt. `iml` can also be an array.
    """
    imls = dstore['oqparam'].imtls[imt]
    mean_curve = get_mean_curve(dstore, imt, site_id)
    return numpy.interp(imls, mean_curve)[iml]


# ######################### hazard maps ################################### #

# cutoff value for the poe
EPSILON = 1E-30


def compute_hazard_maps(curves, imls, poes):
    """
    Given a set of hazard curve poes, interpolate hazard maps at the specified
    ``poes``.

    :param curves:
        Array of floats of shape N x L. Each row represents a curve, where the
        values in the row are the PoEs (Probabilities of Exceedance)
        corresponding to the ``imls``.
        Each curve corresponds to a geographical location.
    :param imls:
        Intensity Measure Levels associated with these hazard ``curves``. Type
        should be an array-like of floats.
    :param poes:
        Value(s) on which to interpolate a hazard map from the input
        ``curves``.
    :returns:
        An array of shape N x P, where N is the number of curves and P the
        number of poes.
    """
    P = len(poes)
    N, L = curves.shape  # number of levels
    if L != len(imls):
        raise ValueError('The curves have %d levels, %d were passed' %
                         (L, len(imls)))

    log_poes = numpy.log(poes)
    hmap = numpy.zeros((N, P))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        # avoid RuntimeWarning: divide by zero for zero levels
        imls = numpy.log(numpy.array(imls[::-1]))
    for n, curve in enumerate(curves):
        # the hazard curve, having replaced the too small poes with EPSILON
        log_curve = numpy.log([max(poe, EPSILON) for poe in curve[::-1]])
        for p, log_poe in enumerate(log_poes):
            if log_poe > log_curve[-1]:
                # special case when the interpolation poe is bigger than the
                # maximum, i.e the iml must be smaller than the minimum;
                # extrapolate the iml to zero as per
                # https://bugs.launchpad.net/oq-engine/+bug/1292093;
                # then the hmap goes automatically to zero
                pass
            else:
                # exp-log interpolation, to reduce numerical errors
                # see https://bugs.launchpad.net/oq-engine/+bug/1252770
                hmap[n, p] = numpy.exp(numpy.interp(log_poe, log_curve, imls))
    return hmap


def compute_hmaps(curvesNML, imtls, poes, out=None):
    """
    :param curvesNML: an array of shape (N, M, L1)
    :param imtls: a DictArray with M keys
    :param poes: a sequence of P poes
    :param out: optional destination array of shape (N, M, P)
    :returns: array of shape (N, M, P) with the hazard maps
    """
    shape = (len(curvesNML), len(imtls), len(poes))
    if out is None:
        out = numpy.empty(shape)
    elif out.shape != shape:
        raise ValueError(f'Expected shape {shape}, got {out.shape}')
    for m, imls in enumerate(imtls.values()):
        out[:, m] = compute_hazard_maps(curvesNML[:, m], imls, poes)
    return out


def make_uhs(hmap, info):
    """
    Make Uniform Hazard Spectra curves for each location.

    :param hmap:
        array of shape (N, M, P)
    :param info:
        a dictionary with keys poes, imtls, uhs_dt
    :returns:
        a composite array containing uniform hazard spectra
    """
    uhs = numpy.zeros(len(hmap), info['uhs_dt'])
    for p, poe in enumerate(info['poes']):
        for m, imt in enumerate(info['imtls']):
            if imt.startswith(('PGA', 'SA')):
                uhs['%.6f' % poe][imt] = hmap[:, m, p]
    return uhs


def check_hmaps(hcurves, imtls, poes):
    """
    :param hcurves: hazard curves of shape (N, M, L1)
    :param imtls: a dictionary imt -> imls
    :param poes: a list of poes
    :param poes: P poes
    """
    N, M, _L1 = hcurves.shape
    assert M == len(imtls), (M, len(imtls))
    all_poes = []
    for poe in poes:
        all_poes.extend([poe, poe * .99])
    for m, (imt, imls) in enumerate(imtls.items()):
        hmaps = compute_hazard_maps(hcurves[:, m], imls, all_poes)  # (N, 2*P)
        for p, poe in enumerate(poes):
            zeros = []
            lows = []
            for sid in range(N):
                iml = hmaps[sid, p*2]
                iml99 = hmaps[sid, p*2+1]
                if iml + iml99 == 0:  # zero curve
                    zeros.append(sid)
                    continue
                rel_err = abs(iml - iml99) / abs(iml + iml99)
                if rel_err > .05:
                    lows.append(sid)
            if zeros:
                logging.warning(
                    f'There are {imt} zero-curves for sids=%s, {poe=}', zeros)
            elif lows:
                logging.warning(
                    f'The {imt} hazard curve for sids=%s cannot '
                    f'be inverted reliably around {poe=}', lows)


# not used right now
def get_lvl(hcurve, imls, poe):
    """
    :param hcurve: a hazard curve, i.e. array of L1 PoEs
    :param imls: L1 intensity measure levels
    :returns: index of the intensity measure level associated to the poe

    >>> imls = numpy.array([.1, .2, .3, .4])
    >>> hcurve = numpy.array([1., .99, .90, .8])
    >>> int(get_lvl(hcurve, imls, 1))
    0
    >>> int(get_lvl(hcurve, imls, .99))
    1
    >>> int(get_lvl(hcurve, imls, .91))
    2
    >>> int(get_lvl(hcurve, imls, .8))
    3
    """
    [[iml]] = compute_hazard_maps(hcurve.reshape(1, -1), imls, [poe])
    iml -= 1E-10  # small buffer
    return numpy.searchsorted(imls, iml)
