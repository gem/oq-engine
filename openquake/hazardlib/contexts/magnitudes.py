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
Round the magnitudes of the point sources, to reduce the contexts.

The hazard is a sum over the magnitudes of a source and it is a smooth
function of the magnitude, so the magnitudes in an interval (say 6.05, 6.15,
6.25) can be replaced with the central one, by moving the rates there.
Since the small magnitudes are the most frequent and the least dangerous,
moving the rates without changing them would overestimate the hazard: that is
why they are multiplied by 10 ** (RATE_SLOPE * (mag - central_mag)).
"""
import numpy

# determined empirically on two models (SAM and EUR) with truncated
# Gutenberg-Richter MFDs with b-value around 1
RATE_SLOPE = .6


def round_mags(mags_rates, step):
    """
    :param mags_rates: a sorted list of pairs (magnitude, occurrence rate)
    :param step: width of the magnitude intervals
    :returns: a dictionary magnitude -> modified rate; the magnitudes are a
              subset of the original ones

    The intervals start from the smallest magnitude, so the range of the
    magnitudes is respected:

    >>> dic = round_mags([(5.05, .1), (5.15, .08), (5.25, .06), (5.35, .05)],
    ...                  .3)
    >>> [(mag, round(rate, 4)) for mag, rate in dic.items()]
    [(5.15, 0.236), (5.35, 0.05)]
    """
    mags, rates = numpy.array(mags_rates, float).T
    # NB: 1E-6 is needed since (5.35 - 5.05) / .3 can be smaller than 1
    idxs = numpy.floor((mags - mags[0]) / step + 1E-6)
    out = {}
    for idx in numpy.unique(idxs):
        ok, = numpy.where(idxs == idx)
        center = (mags[ok[0]] + mags[ok[-1]]) / 2
        # closest magnitude, the smallest one in case of a tie
        c = ok[numpy.abs(mags[ok] - center).round(6).argmin()]
        factors = 10. ** (RATE_SLOPE * (mags[ok] - mags[c]))
        # use the original float, since it is a key in src.get_planar
        out[mags_rates[c][0]] = float(rates[ok] @ factors)
    return out


def set_mag_rates(srcs, step):
    """
    Set the attribute .mag_rates (see round_mags) on the point sources for
    which the rounding reduces the magnitudes. It must be called after the
    filtering of the magnitudes.

    :param srcs: a list of sources
    :param step: width of the magnitude intervals
    """
    for src in srcs:
        # NB: the sources modified by the uncertainties are ignored, since
        # their rates are changed later on, and so are the non-Poissonian ones
        if (src.code not in b'pP' or src.bysrc_unc or
                hasattr(src.temporal_occurrence_model, 'get_pmf')):
            continue
        pairs = src.get_annual_occurrence_rates()
        dic = round_mags(pairs, step)
        if len(dic) < len(pairs):
            src.mag_rates = dic
