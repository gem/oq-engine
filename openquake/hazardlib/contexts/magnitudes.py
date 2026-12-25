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
Round the magnitudes of the point and fault sources, to reduce the contexts.

The hazard is a sum over the magnitudes of a source and it is a smooth
function of the magnitude, so the magnitudes in an interval (say 6.05, 6.15,
6.25) can be replaced with the central one, by moving the rates there.
Since the small magnitudes are the most frequent and the least dangerous,
moving the rates without changing them would overestimate the hazard: that is
why they are multiplied by 10 ** (RATE_SLOPE * (mag - central_mag)).
"""
import copy
import numpy
from openquake.hazardlib.mfd.arbitrary_mfd import ArbitraryMFD

# determined empirically on two models (SAM and EUR) with truncated
# Gutenberg-Richter MFDs with b-value around 1
RATE_SLOPE = .6

# maximum width of the magnitude intervals for the faults: the hazard near a
# fault is dominated by a single source and the rounding changes the size and
# the positions of its ruptures. The errors (p99_norm, see autogrid) with a
# width of .3 are .51 and .37 for the demos with a simple and a complex fault;
# with a width of .5 they are 1.0 and 1.4
MAX_FAULT_STEP = .3

# the magnitudes are not merged if the number of ruptures changes abruptly,
# i.e. when the big ruptures stop to fit in a part of the fault: by merging
# them the hazard near that part would be overestimated, even by several
# percent for a subduction interface
MAX_COUNT_RATIO = 1.5


def round_mags(mags_rates, step, counts=None):
    """
    :param mags_rates: a sorted list of pairs (magnitude, occurrence rate)
    :param step: width of the magnitude intervals
    :param counts: number of ruptures for each magnitude (for the faults);
                   a new interval starts where it changes abruptly
    :returns: a dictionary magnitude -> modified rate; the magnitudes are a
              subset of the original ones

    The intervals start from the smallest magnitude, so the range of the
    magnitudes is respected:

    >>> dic = round_mags([(5.05, .1), (5.15, .08), (5.25, .06), (5.35, .05)],
    ...                  .3)
    >>> [(mag, round(rate, 4)) for mag, rate in dic.items()]
    [(5.15, 0.236), (5.35, 0.05)]
    """
    if counts is not None:
        n = numpy.array(counts, float)
        ratios = numpy.maximum(n[1:], n[:-1]) / numpy.minimum(n[1:], n[:-1])
        cuts, = numpy.where(ratios > MAX_COUNT_RATIO)
        out = {}
        for start, stop in zip([0, *cuts + 1], [*cuts + 1, len(n)]):
            out.update(round_mags(mags_rates[start:stop], step))
        return out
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


def _replace_mfd(src, mags_rates):
    # returns a copy of the source without the values cached by count_ruptures
    new = copy.copy(src)
    new.mfd = ArbitraryMFD(*map(list, zip(*mags_rates)))
    new._num_ruptures = 0  # recomputed
    for name in ('_nr', '_ncols', '_rupture_count', '_rupture_rates'):
        vars(new).pop(name, None)
    return new


def _count_by_mag(src):
    # number of ruptures for each magnitude of a fault source
    src.count_ruptures()
    return src._nr if src.code in b'SC' else list(src._rupture_count.values())


def round_faults(srcs, step, min_mag=0):
    """
    Reduce the magnitudes of the simple, complex and kite fault sources, see
    round_mags. It must be called before the splitting of the sources.

    :param srcs: a list of sources
    :param step: width of the magnitude intervals, at most MAX_FAULT_STEP
    :param min_mag: the smaller magnitudes are discarded before the rounding
    :returns: a list with the same length; the modified sources are copies
    """
    step = min(step, MAX_FAULT_STEP)
    out = []
    for src in srcs:
        # NB: the characteristic faults have a fixed geometry and usually a
        # single magnitude; see set_mag_rates for the other excluded sources
        if (src.code in b'SCK' and not src.bysrc_unc and
                not hasattr(src.temporal_occurrence_model, 'get_pmf')):
            pairs = [(mag, rate) for mag, rate in
                     src.mfd.get_annual_occurrence_rates()
                     if rate > 0 and mag >= min_mag]
            if len(pairs) > 1:
                counts = _count_by_mag(_replace_mfd(src, pairs))
                # NB: in a kite fault close magnitudes can be counted together
                if len(counts) == len(pairs) and min(counts) > 0:
                    dic = round_mags(pairs, step, counts)
                    if len(dic) < len(pairs):
                        src = _replace_mfd(src, list(dic.items()))
        out.append(src)
    return out
