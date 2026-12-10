# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2015-2020 GEM Foundation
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
import warnings

import numpy as np

from openquake.hazardlib.gsim.base import NotVerifiedWarning
from openquake.hazardlib.gsim.zhang_zhao_2005 import (
    Zhang_Zhao2005SInter,
    Zhang_Zhao2005SSlab,
    Zhang_Zhao2005Crust)
from openquake.hazardlib.imt import LSD
from openquake.hazardlib.tests.gsim.utils import BaseGSIMTestCase



class Zhang_Zhao2005_Sinter_TestCase(BaseGSIMTestCase):
    GSIM_CLASS = Zhang_Zhao2005SInter

    # Verification tables provided by P. R. Jadhav and D. Wijewickreme
    
    def test_mean(self):
        
        self.check('ZHANG05/Zhang2005SInter_MEAN.csv',
                   max_discrep_percentage=0.47)

    def test_std_total(self):
        self.check('ZHANG05/Zhang2005SInter_STDDEV.csv',
                   max_discrep_percentage=0.1)

class Zhang_Zhao2005_SSlab_TestCase(BaseGSIMTestCase):
    GSIM_CLASS = Zhang_Zhao2005SSlab

    # Verification tables provided by P. R. Jadhav and D. Wijewickreme
    
    def test_mean(self):
        
        self.check('ZHANG05/Zhang2005SSlab_MEAN.csv',
                   max_discrep_percentage=0.47)

    def test_std_total(self):
        self.check('ZHANG05/Zhang2005SSlab_STDDEV.csv',
                   max_discrep_percentage=0.1)  

class Zhang_Zhao2005_Crust_TestCase(BaseGSIMTestCase):
    GSIM_CLASS = Zhang_Zhao2005Crust

    # Verification tables provided by P. R. Jadhav and D. Wijewickreme
    
    def test_mean(self):
        
        self.check('ZHANG05/Zhang2005Crust_MEAN.csv',
                   max_discrep_percentage=0.47)

    def test_std_total(self):
        self.check('ZHANG05/Zhang2005Crust_STDDEV.csv',
                   max_discrep_percentage=0.1)


class Zhang_Zhao2005CrustPerSiteTestCase(unittest.TestCase):
    # Crust compute previously indexed ctx.rake/ctx.mag with the IMT
    # index, so the fault-mechanism and M >= 6.5 branches were decided
    # by whichever site happened to live at that position and then
    # applied to every site. Mix two rupture types in one batch and
    # assert each site gets its own branch. Also compare against a
    # single-site call for each rupture type.
    def test_per_site_branches(self):
        dt = [('mag', '<f8'), ('rake', '<f8'), ('rrup', '<f8'),
              ('hypo_depth', '<f8'), ('slope', '<f8'),
              ('freeface_ratio', '<f8'), ('T_15', '<f8'),
              ('F_15', '<f8'), ('D50_15', '<f8'), ('sids', '<u4')]
        mixed = np.array([
            (7.0, 90.0, 10.0, 10.0, 1.0, 0.0, 1.0, 10.0, 0.2, 0),
            (5.0,  0.0, 10.0, 10.0, 1.0, 0.0, 1.0, 10.0, 0.2, 1),
        ], dt).view(np.recarray)
        reverse_only = np.array(
            [(7.0, 90.0, 10.0, 10.0, 1.0, 0.0, 1.0, 10.0, 0.2, 0)],
            dt).view(np.recarray)
        strike_only = np.array(
            [(5.0,  0.0, 10.0, 10.0, 1.0, 0.0, 1.0, 10.0, 0.2, 0)],
            dt).view(np.recarray)
        with warnings.catch_warnings():
            warnings.simplefilter('ignore', NotVerifiedWarning)
            gsim = Zhang_Zhao2005Crust()
        imts = [LSD()]

        def predict(ctx):
            mean = np.zeros((1, len(ctx)))
            z = np.zeros_like(mean)
            gsim.compute(ctx, imts, mean, z.copy(), z.copy(), z.copy())
            return mean[0]

        mix = predict(mixed)
        rev = predict(reverse_only)
        stk = predict(strike_only)
        self.assertAlmostEqual(mix[0], rev[0], places=10)
        self.assertAlmostEqual(mix[1], stk[0], places=10)
        self.assertNotAlmostEqual(mix[0], mix[1], places=2)