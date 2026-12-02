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

from openquake.hazardlib.gsim.si_midorikawa_1999 import SiMidorikawa1999Asc, \
    SiMidorikawa1999SInter, SiMidorikawa1999SSlab, \
    SiMidorikawa1999SInterNorthEastCorrection, \
    SiMidorikawa1999SSlabNorthEastCorrection, \
    SiMidorikawa1999SInterSouthWestCorrection, \
    SiMidorikawa1999SSlabSouthWestCorrection
import numpy as np
import pytest
from openquake.hazardlib.gsim.si_midorikawa_1999 import (
    _apply_amplification_factor)
from openquake.hazardlib.tests.gsim.utils import BaseGSIMTestCase


def test_mixed_vs30():
    values = np.array([400., 600., 800.])
    mean = np.array([1., 2., 3.])
    combined = _apply_amplification_factor(1.5, mean, values)
    separate = np.array([
        _apply_amplification_factor(1.5, mean[i:i+1], values[i:i+1])[0]
        for i in range(len(values))])
    np.testing.assert_allclose(combined, separate)
    with pytest.raises(ValueError, match='do not support'):
        _apply_amplification_factor(1.5, mean, np.array([400., 500., 800.]))
# test data was generated using alternative implementation of GMPE.


class SiMidorikawa1999AscTestCase(BaseGSIMTestCase):
    GSIM_CLASS = SiMidorikawa1999Asc

    def test_mean(self):
        self.check('SM99/SM99ASC_MEAN.csv',
                   max_discrep_percentage=0.1)

    def test_mean_pga(self):
        self.check('SM99/SM99ASC_MEAN_PGA.csv',
                   max_discrep_percentage=0.1)

    def test_mean_pga_vs800(self):
        self.check('SM99/SM99ASC_MEAN_PGA_vs800.csv',
                   max_discrep_percentage=0.1)

    def test_total_stddev(self):
        self.check('SM99/SM99ASC_STD_TOTAL.csv',
                   max_discrep_percentage=0.1)


class SiMidorikawa1999SInterTestCase(BaseGSIMTestCase):
    GSIM_CLASS = SiMidorikawa1999SInter

    def test_mean(self):
        self.check('SM99/SM99SInter_MEAN.csv',
                   max_discrep_percentage=0.1)

    def test_total_stddev(self):
        self.check('SM99/SM99SInter_STD_TOTAL.csv',
                   max_discrep_percentage=0.1)


class SiMidorikawa1999SInterNECorrTestCase(BaseGSIMTestCase):
    GSIM_CLASS = SiMidorikawa1999SInterNorthEastCorrection

    def test_mean(self):
        self.check(
            'SM99/SM99SInterNECorr_MEAN.csv', max_discrep_percentage=0.1)

    def test_mean_pga(self):
        self.check(
            'SM99/SM99SInterNECorr_MEAN_PGA.csv', max_discrep_percentage=0.1)

    def test_total_stddev(self):
        self.check(
            'SM99/SM99SInterNECorr_STD_TOTAL.csv', max_discrep_percentage=0.1)


class SiMidorikawa1999SInterSWCorrTestCase(BaseGSIMTestCase):
    GSIM_CLASS = SiMidorikawa1999SInterSouthWestCorrection

    def test_mean(self):
        self.check(
            'SM99/SM99SInterSWCorr_MEAN.csv', max_discrep_percentage=0.1)

    def test_mean_pga(self):
        self.check(
            'SM99/SM99SInterSWCorr_MEAN_PGA.csv', max_discrep_percentage=0.1)

    def test_total_stddev(self):
        self.check(
            'SM99/SM99SInterSWCorr_STD_TOTAL.csv', max_discrep_percentage=0.1)


class SiMidorikawa1999SSlabTestCase(BaseGSIMTestCase):
    GSIM_CLASS = SiMidorikawa1999SSlab

    def test_mean(self):
        self.check('SM99/SM99SSlab_MEAN.csv',
                   max_discrep_percentage=0.1)

    def test_total_stddev(self):
        self.check('SM99/SM99SSlab_STD_TOTAL.csv',
                   max_discrep_percentage=0.1)


class SiMidorikawa1999SSlabNECorrTestCase(BaseGSIMTestCase):
    GSIM_CLASS = SiMidorikawa1999SSlabNorthEastCorrection

    def test_mean(self):
        self.check(
            'SM99/SM99SSlabNECorr_MEAN.csv', max_discrep_percentage=0.1)

    def test_mean_pga(self):
        self.check(
            'SM99/SM99SSlabNECorr_MEAN_PGA.csv', max_discrep_percentage=0.1)

    def test_total_stddev(self):
        self.check(
            'SM99/SM99SSlabNECorr_STD_TOTAL.csv', max_discrep_percentage=0.1)


class SiMidorikawa1999SSlabSWCorrTestCase(BaseGSIMTestCase):
    GSIM_CLASS = SiMidorikawa1999SSlabSouthWestCorrection

    def test_mean(self):
        self.check(
            'SM99/SM99SSlabSWCorr_MEAN.csv', max_discrep_percentage=0.1)

    def test_mean_pga(self):
        self.check(
            'SM99/SM99SSlabSWCorr_MEAN_PGA.csv', max_discrep_percentage=0.1)

    def test_total_stddev(self):
        self.check(
            'SM99/SM99SSlabSWCorr_STD_TOTAL.csv', max_discrep_percentage=0.1)
