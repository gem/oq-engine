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

"""Collapse equivalent rupture-site contexts."""

import numpy


# Paired distance names expand to their component ctx columns.
_PAIRED_DISTANCE_COLS = {
    'clon_clat': ('clon', 'clat', 'cdep'),
    'rx_ry0': ('rx', 'ry0'),
}

# True coordinates (angular lon/lat): grouped exactly so rays at
# different origins stay distinct.
EXACT_DISTANCE_COLS = frozenset({'clon', 'clat', 'cdep'})

# Fields skipped by minimum_distance clipping. The floor is only
# meaningful for scalar distance magnitudes (rrup, rjb, rhypo, repi);
# clipping angular lon/lat or the signed rx / ry0 would silently
# corrupt the GMM's hanging-wall / on-strike branches. Log-binning on
# rx / ry0 in collapse_ctx already preserves sign, so they stay there.
UNCLIPPED_DISTANCE_COLS = frozenset({'clon', 'clat', 'cdep', 'rx', 'ry0'})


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
    dparam_set = set(dparams) | {'rrup'}
    exact_cols = set()
    # Expand paired names; angular coords go to exact grouping, signed
    # distances (rx, ry0) stay with the log-binned dparams.
    for pair, cols in _PAIRED_DISTANCE_COLS.items():
        if pair in dparam_set:
            dparam_set.discard(pair)
            for col in cols:
                if col in EXACT_DISTANCE_COLS:
                    exact_cols.add(col)
                else:
                    dparam_set.add(col)
    # Catch coordinates declared individually (e.g. Zhao2016 slab).
    for col in EXACT_DISTANCE_COLS & dparam_set:
        dparam_set.discard(col)
        exact_cols.add(col)
    dparams = sorted(dparam_set & names)
    exact_dparams = sorted(exact_cols & names)
    cols = _rup_key_cols(ctx, rparams)  # sids and rounded rupture params
    for par in exact_dparams:
        cols.append(_key_col(ctx[par], par))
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
