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

"""Build rupture-site contexts and evaluate ground-motion models."""

from .maker import (
    ContextMaker, FarAwayRupture, Oq,
    concat, trivial, get_num_distances, simple_cmaker, combine_pmf,
    get_dists, mean_stds, get_mean_stds, bymag, STD_TYPES, MEA, STD,
    COLLAPSE_PAIRS, U8, I32, U32, F16, F32, F64, TWO16, TWO20, TWO24, TWO32)
from .rupture import RuptureContext

__all__ = [
    'ContextMaker', 'RuptureContext', 'FarAwayRupture', 'Oq',
    'concat', 'trivial', 'get_num_distances', 'simple_cmaker', 'combine_pmf',
    'get_dists', 'mean_stds', 'get_mean_stds', 'bymag', 'STD_TYPES', 'MEA',
    'STD', 'COLLAPSE_PAIRS', 'U8', 'I32', 'U32', 'F16', 'F32', 'F64',
    'TWO16', 'TWO20', 'TWO24', 'TWO32',
]
