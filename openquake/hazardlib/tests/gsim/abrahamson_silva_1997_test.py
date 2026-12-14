# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2014-2026 GEM Foundation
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

from openquake.hazardlib.contexts import RuptureContext
from openquake.hazardlib.gsim.abrahamson_silva_1997 import (AbrahamsonSilva1997,
                                                            AbrahamsonSilva1997Vertical)
from openquake.hazardlib.imt import PGA, SA

from openquake.hazardlib.tests.gsim.utils import BaseGSIMTestCase

# Test data have been generated from Fortran implementation
# (subroutine getAS in HazFXv.f code) available from
# http://earthquake.usgs.gov/hazards/products/ak/2007/software/


class AbrahamsonSilva1997TestCase(BaseGSIMTestCase):
    GSIM_CLASS = AbrahamsonSilva1997

    def test_mean_ss(self):
        self.check('AS97/AS97_MEAN_SS.csv',
                   max_discrep_percentage=0.2)

    def test_mean_reverse(self):
        self.check('AS97/AS97_MEAN_REVERSE.csv',
                   max_discrep_percentage=0.1)

    def test_std_total(self):
        self.check('AS97/AS97_STD_TOTAL.csv',
                   max_discrep_percentage=0.1)

class AbrahamsonSilva1997VerticalTestCase(BaseGSIMTestCase):
    GSIM_CLASS = AbrahamsonSilva1997Vertical

    def test_mean_ss(self):
        self.check('AS97/AS97_MEAN_DS_V.csv',
                   max_discrep_percentage=0.1)

    def test_mean_reverse(self):
        self.check('AS97/AS97_MEAN_ROCK_V.csv',
                   max_discrep_percentage=0.1)

    def test_std_total(self):
        self.check('AS97/AS97_STD_TOTAL_V.csv',
                   max_discrep_percentage=0.1)


class AbrahamsonSilva1997ImtOrderTestCase(unittest.TestCase):
    # PGA median must be independent of the order of imts passed to compute,
    # i.e. the PGA branch must use PGA coefficients for the f5 site term even
    # when a longer-period SA precedes PGA in the imts list.
    def test_pga_invariant_to_imt_order(self):
        gsim = AbrahamsonSilva1997()
        ctx = RuptureContext()
        ctx.mag = np.array([6.5])
        ctx.rake = np.array([0.0])
        ctx.rrup = np.array([10.0])
        ctx.vs30 = np.array([300.0])
        ctx.sids = np.array([0])

        def pga_median(imts):
            mean = np.zeros((len(imts), 1))
            z = np.zeros_like(mean)
            gsim.compute(ctx, imts, mean, z.copy(), z.copy(), z.copy())
            idx = [i for i, im in enumerate(imts) if im.string == 'PGA'][0]
            return np.exp(mean[idx, 0])

        m1 = pga_median([PGA(), SA(1.0)])
        m2 = pga_median([SA(1.0), PGA()])
        self.assertAlmostEqual(m1, m2, places=6)
        self.assertAlmostEqual(m1, 0.2714, places=3)