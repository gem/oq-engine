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

"""
Exceedance probabilities of the models that integrate over the average or
maximum displacement (AD/MD), at Mw 7, against an independent adaptive
quadrature (mpmath) of the continuous integrals:

- P(D > d) = E[S(d / X)], with log10 X normal, truncated at +/-3 sigma and
  renormalised, and S the survival function of D/X;
- Moss et al. (2022), D/MD: D = MD min(B, 1), with MD not truncated, so
  P(D > d) = integral over MD > d of S(d / MD).

The central values of the four truncated cases and of Youngs et al. (2003)
check the weights to 5e-6, renormalisation included; their tail values (to
1e-3) are controlled by the weight of the upper end of the truncation
range. Both values of Moss et al. (2022) are checked to 1e-3, the tail one
being controlled by the clipping of D/MD at 1.
"""

import pytest
from numpy.testing import assert_allclose

from openquake.pfd.primary_surf_displ import (
    Moss2022PrimaryFD, MossRoss2011PrimaryFD, Takao2013PrimaryFD)
from openquake.pfd.secondary_surf_displ import Youngs2003SecondaryFD


@pytest.mark.parametrize("model, kind, d, central, tail", [
    (MossRoss2011PrimaryFD, "AD", [1., 16.], 0.4918394793, 2.62338609e-06),
    (MossRoss2011PrimaryFD, "MD", [1., 16.], 0.4661581864, 1.44515605e-04),
    (Takao2013PrimaryFD, "AD", [1., 40.], 0.4322546712, 1.01268172e-05),
    (Takao2013PrimaryFD, "MD", [2., 50.], 0.2921424015, 1.87324864e-05),
])
def test_principal_displacement(model, kind, d, central, tail):
    got = model(norm_disp_type=kind).get_prob(d, 0.3, 7.)[:, 0]  # x/L 0.3
    assert_allclose(got[0], central, rtol=5e-6)
    assert_allclose(got[1], tail, rtol=1e-3)


def test_youngs2003_distributed_displacement():
    # hanging wall (rx > 0), r = 1 km, 85th percentile
    got = Youngs2003SecondaryFD().get_prob([0.3, 10.], 7., 1., 1.)[0]
    assert_allclose(got[0], 0.5553601806, rtol=5e-6)
    assert_allclose(got[1], 3.49486634e-04, rtol=1e-3)


def test_moss2022_maximum_displacement():
    # D/MD samples >= 1 set to 1, as in the report's Appendix C; x/L = 0.5
    got = Moss2022PrimaryFD().get_prob(
        [1., 5., 150., -1.], 0.5, 7., version="MD")
    assert_allclose(got[:2], [0.4355696246, 5.85133149e-03], rtol=1e-3)
    # D cannot exceed MD: P(D > 150 m) <= P(MD > 150 m) = 4.1671e-19
    assert 0. < got[2] <= 4.1671e-19
    assert got[3] == 1.  # D > 0
