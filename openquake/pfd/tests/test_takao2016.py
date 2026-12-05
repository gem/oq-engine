# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2024-2026 Yen-Shin Chen (OGS), GEM Foundation
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful, but
# WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.

import pytest
from numpy.testing import assert_allclose

from openquake.pfd.secondary_surf_displ import Takao2016SecondaryFD


# Reference PoEs from mpmath quadrature of the Takao (2016) Table 1
# gamma survival function over log10(PAD/m) = -4.80 + 0.69 Mw + 0.36 Z,
# with standard normal Z truncated at +/-n_sigma and renormalized.
@pytest.mark.parametrize("params, mag, r_km, expected", [
    ({}, 6.5, [0., 5.],  # default: case 2, n_sigma=3
     [[0.9870247243, 0.8110448907, 0.1822323674],
      [0.9550827934, 0.5623177895, 0.0355648737]]),
    ({"case": 1}, 6.5, 5., [[0.9523286759, 0.5588321804, 0.0359982968]]),
    ({"case": 2, "n_sigma": 2.}, 7.5, 5.,
     [[0.9946151635, 0.9050499762, 0.3360596193]]),
])
def test_exceedance_probability(params, mag, r_km, expected):
    got = Takao2016SecondaryFD(**params).get_prob([0.01, 0.1, 1.], mag, r_km)
    assert_allclose(got, expected, rtol=5e-4)


@pytest.mark.parametrize("case", [3, 1.5])
def test_invalid_case(case):
    with pytest.raises(ValueError, match="case"):
        Takao2016SecondaryFD(case=case)


def test_maximum_displacement_is_unsupported():
    with pytest.raises(ValueError, match="norm_disp_type"):
        Takao2016SecondaryFD(norm_disp_type="MD")
    model = Takao2016SecondaryFD()
    with pytest.raises(ValueError, match="norm_disp_type"):
        model.get_prob(0.1, 7., 0., norm_disp_type="MD")
    with pytest.raises(ValueError, match="norm_disp_type"):
        model.get_prob_norm_displ(0.1, 0., norm_disp_type="MD")
