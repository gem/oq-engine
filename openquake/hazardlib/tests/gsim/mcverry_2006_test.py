# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2012-2026 GEM Foundation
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

from openquake.hazardlib.contexts import RuptureContext
from openquake.hazardlib.gsim.base import NotVerifiedWarning
from openquake.hazardlib.gsim.mcverry_2006 import (
    McVerry2006Asc,
    McVerry2006SInter,
    McVerry2006SSlab,
    McVerry2006Volc,
    McVerry2006AscSC,
    McVerry2006SInterSC,
    McVerry2006SSlabSC,
    McVerry2006VolcSC,
    McVerry2006Chch,
    McVerry2006ChchAdditionalSigma)
from openquake.hazardlib.imt import PGA
from openquake.hazardlib.tests.gsim.utils import BaseGSIMTestCase

# Test data generated from MS Excel implementation from G. McVerry
# filename: NZSAallTmagwgtcorrected.xls (supplied 11 September 2014)


class McVerry2006AscTestCase(BaseGSIMTestCase):
    GSIM_CLASS = McVerry2006Asc

    def test_all(self):
        self.check('MCVERRY2006/McVerry2006Asc_MEAN.csv',
                   'MCVERRY2006/McVerry2006Asc_STD_INTRA.csv',
                   'MCVERRY2006/McVerry2006Asc_STD_INTER.csv',
                   'MCVERRY2006/McVerry2006Asc_STD_TOTAL.csv',
                   max_discrep_percentage=0.1)


class McVerry2006AscSCTestCase(BaseGSIMTestCase):
    GSIM_CLASS = McVerry2006AscSC

    def test_all(self):
        self.check('MCVERRY2006/McVerry2006AscSC_MEAN.csv',
                   'MCVERRY2006/McVerry2006AscSC_STD_INTRA.csv',
                   'MCVERRY2006/McVerry2006AscSC_STD_INTER.csv',
                   'MCVERRY2006/McVerry2006AscSC_STD_TOTAL.csv',
                   max_discrep_percentage=0.1)


class McVerry2006SInterTestCase(BaseGSIMTestCase):
    GSIM_CLASS = McVerry2006SInter

    def test_all(self):
        self.check('MCVERRY2006/McVerry2006SInter_MEAN.csv',
                   'MCVERRY2006/McVerry2006SInter_STD_INTRA.csv',
                   'MCVERRY2006/McVerry2006SInter_STD_INTER.csv',
                   'MCVERRY2006/McVerry2006SInter_STD_TOTAL.csv',
                   max_discrep_percentage=0.1)


class McVerry2006SInterSCTestCase(BaseGSIMTestCase):
    GSIM_CLASS = McVerry2006SInterSC

    def test_all(self):
        self.check('MCVERRY2006/McVerry2006SInterSC_MEAN.csv',
                   'MCVERRY2006/McVerry2006SInterSC_STD_INTRA.csv',
                   'MCVERRY2006/McVerry2006SInterSC_STD_INTER.csv',
                   'MCVERRY2006/McVerry2006SInterSC_STD_TOTAL.csv',
                   max_discrep_percentage=0.1)


class McVerry2006SSlabTestCase(BaseGSIMTestCase):
    GSIM_CLASS = McVerry2006SSlab

    def test_all(self):
        self.check('MCVERRY2006/McVerry2006SSlab_MEAN.csv',
                   'MCVERRY2006/McVerry2006SSlab_STD_INTRA.csv',
                   'MCVERRY2006/McVerry2006SSlab_STD_INTER.csv',
                   'MCVERRY2006/McVerry2006SSlab_STD_TOTAL.csv',
                   max_discrep_percentage=0.1)


class McVerry2006SSlabSCTestCase(BaseGSIMTestCase):
    GSIM_CLASS = McVerry2006SSlabSC

    def test_all(self):
        self.check('MCVERRY2006/McVerry2006SSlabSC_MEAN.csv',
                   'MCVERRY2006/McVerry2006SSlabSC_STD_INTRA.csv',
                   'MCVERRY2006/McVerry2006SSlabSC_STD_INTER.csv',
                   'MCVERRY2006/McVerry2006SSlabSC_STD_TOTAL.csv',
                   max_discrep_percentage=0.1)


class McVerry2006VolcTestCase(BaseGSIMTestCase):
    GSIM_CLASS = McVerry2006Volc

    def test_all(self):
        self.check('MCVERRY2006/McVerry2006Volc_MEAN.csv',
                   'MCVERRY2006/McVerry2006Volc_STD_INTRA.csv',
                   'MCVERRY2006/McVerry2006Volc_STD_INTER.csv',
                   'MCVERRY2006/McVerry2006Volc_STD_TOTAL.csv',
                   max_discrep_percentage=0.1)


class McVerry2006VolcSCTestCase(BaseGSIMTestCase):
    GSIM_CLASS = McVerry2006VolcSC

    def test_all(self):
        self.check('MCVERRY2006/McVerry2006VolcSC_MEAN.csv',
                   'MCVERRY2006/McVerry2006VolcSC_STD_INTRA.csv',
                   'MCVERRY2006/McVerry2006VolcSC_STD_INTER.csv',
                   'MCVERRY2006/McVerry2006VolcSC_STD_TOTAL.csv',
                   max_discrep_percentage=0.1)


class McVerry2006ChchAdditionalSigmaTestCase(unittest.TestCase):
    # The McVerry2006ChchAdditionalSigma subclass must add its class-level
    # additional_sigma (0.35) to the total sigma in quadrature; previously
    # the compute branch zeroed it out and _get_stddevs ignored the argument,
    # so the subclass returned the same sigma as the base McVerry2006Chch.
    def _compute_pga(self, cls):
        with warnings.catch_warnings():
            warnings.simplefilter('ignore', NotVerifiedWarning)
            g = cls()
        ctx = RuptureContext()
        ctx.mag = np.array([6.0])
        ctx.rake = np.array([0.0])
        ctx.rrup = np.array([20.0])
        ctx.hypo_depth = np.array([10.0])
        ctx.siteclass = np.array([b'C'])
        ctx.in_cshm = np.array([True])
        ctx.sids = np.array([0])
        imts = [PGA()]
        mean = np.zeros((1, 1))
        sig = np.zeros_like(mean)
        tau = np.zeros_like(mean)
        phi = np.zeros_like(mean)
        g.compute(ctx, imts, mean, sig, tau, phi)
        return mean[0, 0], sig[0, 0], tau[0, 0], phi[0, 0]

    def test_additional_sigma_in_quadrature(self):
        _, sig_base, tau_base, phi_base = self._compute_pga(McVerry2006Chch)
        _, sig_add, tau_add, phi_add = self._compute_pga(
            McVerry2006ChchAdditionalSigma)
        a = 0.35
        self.assertAlmostEqual(
            sig_add, np.sqrt(sig_base**2 + a**2), places=6)
        self.assertAlmostEqual(
            tau_add, np.sqrt(tau_base**2 + a**2 / 2), places=6)
        self.assertAlmostEqual(
            phi_add, np.sqrt(phi_base**2 + a**2 / 2), places=6)
        self.assertGreater(sig_add, sig_base)
