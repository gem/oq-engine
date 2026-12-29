# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2013-2026 GEM Foundation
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
# along with OpenQuake. If not, see <http://www.gnu.org/licenses/>.

from openquake.hazardlib.imt import PGA, PGV
from openquake.hazardlib.gsim.shahjouei_pezeshk_2016 import (
    ShahjoueiPezeshk2016)
from openquake.hazardlib.tests.gsim.utils import BaseGSIMTestCase


class ShahjoueiPezeshk2016TestCase(BaseGSIMTestCase):
    GSIM_CLASS = ShahjoueiPezeshk2016

    # Test data were obtained from a MATLAB tool created and verified with
    # original paper by Abhineet Gupta
    # The data of the values of the mean PGA and SA are in g's.

    def test_all(self):
        self.check('SHPZ16/SHPZ16_MEAN.csv',
                   'SHPZ16/SHPZ16_STD_TOTAL.csv',
                   max_discrep_percentage=0.5)

    def test_std_continuity(self):
        # the two branches of equation (4) meet at M 6.5
        for imt, psi in ((PGA(), -6.898E-3), (PGV(), -3.054E-5)):
            C = ShahjoueiPezeshk2016.COEFFS[imt]
            self.assertAlmostEqual(C['c12'] * 6.5 + C['c13'],
                                   psi * 6.5 + C['c14'], delta=0.02)
