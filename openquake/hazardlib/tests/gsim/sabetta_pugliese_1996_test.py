# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2013-2023 GEM Foundation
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

import unittest

import numpy as np

from openquake.hazardlib.gsim.sabetta_pugliese_1996 import SabettaPugliese1996
from openquake.hazardlib.imt import PGV
from openquake.hazardlib.tests.gsim.utils import BaseGSIMTestCase

# Test data provided by INGV


class SabettaPugliese1996TestCase(BaseGSIMTestCase):
    GSIM_CLASS = SabettaPugliese1996

    # Tables provided by INGV (Giovanni Lanzano- Vera D'Amico)
    MEAN_FILE = "SP96/SP96_MPS04_MEAN.csv"
    STD_FILE = "SP96/SP96_MPS04_STD_TOTAL.csv"
    
    def test_all(self):
        self.check(self.MEAN_FILE, self.STD_FILE,
                   max_discrep_percentage=0.1)


class SabettaPugliese1996PGVTestCase(unittest.TestCase):
    # PGV was previously treated as an acceleration in g (subtracting
    # ln(100) and ln(g)) instead of a velocity in cm/s; the median came
    # out ~1000x too small. Check the units at a known scenario.
    def test_pgv_cm_s(self):
        dt = [('mag', '<f8'), ('rake', '<f8'), ('repi', '<f8'),
              ('vs30', '<f8'), ('sids', '<u4')]
        ctx = np.array([(6.0, 0.0, 20.0, 600.0, 0)], dt).view(np.recarray)
        gsim = SabettaPugliese1996()
        mean = np.zeros((1, 1))
        z = np.zeros_like(mean)
        gsim.compute(ctx, [PGV()], mean, z.copy(), z.copy(), z.copy())
        pgv_cm_s = float(np.exp(mean[0, 0]))
        self.assertGreater(pgv_cm_s, 1.0)
        self.assertLess(pgv_cm_s, 50.0)

