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

from openquake.hazardlib.gsim.atkinson_boore_2006 import (
    AtkinsonBoore2006, AtkinsonBoore2006Modified2011)
from openquake.hazardlib.imt import PGA, from_string
from openquake.hazardlib.contexts import RuptureContext, get_mean_stds
from openquake.hazardlib.tests.gsim.utils import BaseGSIMTestCase

import numpy


class AtkinsonBoore2006TestCase(BaseGSIMTestCase):
    GSIM_CLASS = AtkinsonBoore2006

    # Test data generated from Fortran implementation
    # of Dave Boore (http://www.daveboore.com/pubs_online.html)

    def test_mean1(self):
        self.check('AB06/AB06_MEAN.csv',
                   max_discrep_percentage=0.9)

    def test_std_total1(self):
        self.check('AB06/AB06_STD_TOTAL.csv',
                   max_discrep_percentage=0.1)

    def test_zero_distance(self):
        # test the calculation in case of zero rrup distance (for rrup=0
        # the equations have a singularity). In this case the
        # method should return values equal to the ones obtained by
        # replacing 0 values with 1
        gsim = self.GSIM_CLASS()
        ctx = RuptureContext()
        ctx.sids = [0, 1]
        ctx.vs30 = numpy.array([500.0, 2500.0])
        ctx.mag = 5.0
        ctx.src_id = 0
        ctx.rup_id = 0
        ctx.rrup = numpy.array([0.0, 0.2])
        mean_0, stds_0 = get_mean_stds(gsim, ctx, [PGA()])[:2, 0]
        ctx.rrup = numpy.array([1.0, 0.2])
        mean_01, stds_01 = get_mean_stds(gsim, ctx, [PGA()])[:2, 0]
        numpy.testing.assert_array_equal(mean_0, mean_01)
        numpy.testing.assert_array_equal(stds_0, stds_01)

    # Test data generated from subroutine getAB06 in hazgridXnga2.f

    def test_mean2(self):
        self.check('AB06/AB06MblgAB1987NSHMP140bar_MEAN.csv',
                   max_discrep_percentage=2.1, mag_eq="Mblg87")

    def test_std_total2(self):
        self.check('AB06/AB06MblgAB1987NSHMP140bar_STD_TOTAL.csv',
                   max_discrep_percentage=0.1, mag_eq="Mblg87")

    def test_mean3(self):
        self.check('AB06/AB06MblgJ1996NSHMP140bar_MEAN.csv',
                   max_discrep_percentage=2.2, mag_eq="Mblg96")

    def test_mean4(self):
        self.check('AB06/AB06MwNSHMP140bar_MEAN.csv',
                   max_discrep_percentage=1.9, mag_eq="Mw")

    def test_mean5(self):
        self.check('AB06/AB06MblgAB1987NSHMP200bar_MEAN.csv',
                   max_discrep_percentage=2.1, mag_eq="Mblg87",
                   scale_fac=0.5146)

    # change in stress drop does not affect standard deviation
    def test_std_total5(self):
        self.check('AB06/AB06MblgAB1987NSHMP140bar_STD_TOTAL.csv',
                   max_discrep_percentage=0.1, mag_eq="Mblg87",
                   scale_fac=0.5146)

    def test_mean6(self):
        self.check('AB06/AB06MblgJ1996NSHMP200bar_MEAN.csv',
                   max_discrep_percentage=2.2, mag_eq="Mblg96",
                   scale_fac=0.5146)

    def test_mean7(self):
        self.check('AB06/AB06MwNSHMP200bar_MEAN.csv',
                   max_discrep_percentage=1.9, mag_eq="Mw",
                   scale_fac=0.5146)


class AtkinsonBoore2006Modified2011TestCase(BaseGSIMTestCase):
    GSIM_CLASS = AtkinsonBoore2006Modified2011

    # Test data provided by David M. Boore

    def test_mean(self):
        self.check('AB06/AB06_UPDATE2011_MEAN.csv',
                   max_discrep_percentage=1.0)

    def test_pga_bc_uses_pga_stress_coeffs(self):
        # PGA on the NEHRP B/C boundary (Vs30 ~ 760 m/s) that feeds the
        # nonlinear site term must be evaluated with PGA's row of AB06
        # Table 7, not the target IMT's row. Pre-fix the SA(T) values
        # below differed by up to ~0.1 ln units on Vs30 < 760.
        gmm = AtkinsonBoore2006Modified2011()
        ctx = RuptureContext()
        ctx.sids = numpy.array([0, 1, 2], dtype=numpy.uint32)
        ctx.src_id = 0
        ctx.rup_id = 0
        ctx.vs30 = numpy.array([400., 400., 400.])
        ctx.mag = 5.5
        ctx.rrup = numpy.array([10., 30., 100.])
        expected = {
            'PGA':     [-1.071697, -2.743328, -4.224115],
            'SA(0.2)': [-0.820885, -2.168562, -3.503423],
            'SA(1.0)': [-2.671556, -4.073474, -5.216094],
            'SA(2.0)': [-4.070560, -5.475234, -6.594519],
        }
        for imt_str, exp in expected.items():
            out = get_mean_stds(gmm, ctx, [from_string(imt_str)])[0, 0]
            numpy.testing.assert_allclose(out, exp, rtol=1e-5)
