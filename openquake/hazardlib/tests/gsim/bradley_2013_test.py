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

import numpy as np

from openquake.hazardlib.gsim.bradley_2013 import (
    Bradley2013, Bradley2013Volc,
    _adjust_mean_model, _get_dL2L, _get_dS2S)

from openquake.hazardlib.tests.gsim.utils import BaseGSIMTestCase


class Bradley2013TestCase(BaseGSIMTestCase):
    GSIM_CLASS = Bradley2013

    # Tests developed using MATLAB code from Brendon Bradley
    # available at https://dl.dropboxusercontent.com/u/35408783/webpage/ ....
    # Software/GroundMotions/Bradley2010Gmpe.zip and described at
    # https://sites.google.com/site/brendonabradley/software/ ....
    # canterbury-earthquakes-data
    # Downloaded 26 March 2014.

    def test_mean_strike_slip(self):
        self.check('BRADLEY13/Bradley2013_MEAN_SS.csv',
                   'BRADLEY13/Bradley2013_INTER_EVENT_STDDEV_SS.csv',
                   'BRADLEY13/Bradley2013_INTRA_EVENT_STDDEV_SS.csv',
                   'BRADLEY13/Bradley2013_TOTAL_STDDEV_SS.csv',
                   max_discrep_percentage=0.1)

    def test_mean_reverse(self):
        self.check('BRADLEY13/Bradley2013_MEAN_RV.csv',
                   'BRADLEY13/Bradley2013_INTER_EVENT_STDDEV_RV.csv',
                   'BRADLEY13/Bradley2013_INTRA_EVENT_STDDEV_RV.csv',
                   'BRADLEY13/Bradley2013_TOTAL_STDDEV_RV.csv',
                   max_discrep_percentage=0.1)

    def test_mean_normal(self):
        self.check('BRADLEY13/Bradley2013_MEAN_NM.csv',
                   'BRADLEY13/Bradley2013_INTER_EVENT_STDDEV_NM.csv',
                   'BRADLEY13/Bradley2013_INTRA_EVENT_STDDEV_NM.csv',
                   'BRADLEY13/Bradley2013_TOTAL_STDDEV_NM.csv',
                   max_discrep_percentage=0.1)


class Bradley2013VolcTestCase(BaseGSIMTestCase):
    GSIM_CLASS = Bradley2013Volc

    # Tests developed using MATLAB code from Brendon Bradley
    # available at https://dl.dropboxusercontent.com/u/35408783/webpage/ ....
    # Software/GroundMotions/Bradley2010Gmpe.zip and described at
    # https://sites.google.com/site/brendonabradley/software/ ....
    # canterbury-earthquakes-data
    # Downloaded 26 March 2014.

    def test_all(self):
        self.check('BRADLEY13/Bradley2013Volc_MEAN.csv',
                   'BRADLEY13/Bradley2013Volc_TOTAL_STDDEV.csv',
                   'BRADLEY13/Bradley2013Volc_INTRA_EVENT_STDDEV.csv',
                   'BRADLEY13/Bradley2013Volc_INTER_EVENT_STDDEV.csv',
                   max_discrep_percentage=0.1)


class Bradley2013AdjustMeanModelTestCase(unittest.TestCase):
    # _adjust_mean_model (used by Bradley2013bChchMaps) must add dL2L and
    # dS2S independently at CBD sites; previously they aliased to the same
    # array, so dS2S overwrote dL2L and was then added twice.
    def test_cbd_site_adds_both_terms(self):
        for T in (1.0, 10.0):
            dL2L = _get_dL2L(T)
            dS2S = _get_dS2S('CBD', T)
            in_cshm = np.array([True])
            in_cbd = np.array([True])
            out = _adjust_mean_model(
                'CBD', in_cshm, in_cbd, T, np.zeros(1))
            self.assertAlmostEqual(float(out[0]), dL2L + dS2S, places=10)

    def test_non_cbd_site_is_untouched(self):
        base = np.array([0.5, 0.5])
        in_cshm = np.array([True, True])
        in_cbd = np.array([False, False])
        out = _adjust_mean_model('CBD', in_cshm, in_cbd, 1.0, base)
        np.testing.assert_array_equal(out, base)
