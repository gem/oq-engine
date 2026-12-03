# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2026, GEM Foundation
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
# along with OpenQuake.  If not, see <http://www.gnu.org/licenses/>.

import unittest
import numpy
from openquake.hazardlib import stats, truncnorm

aac = numpy.testing.assert_allclose


class CubicPoETestCase(unittest.TestCase):
    def test_grid_and_truncation(self):
        # Exercise table centres, midpoints, cutoff, tails, and exact path.
        for cutoff in (1e-9, .68, 5., 9.):
            phi = stats.ndtr(cutoff)
            tmax = truncnorm.get_tmax(phi)
            # the levels are ascending, as in the engine
            x = numpy.r_[-numpy.inf, numpy.arange(-10., 10., 1/128), tmax,
                         numpy.nextafter(tmax, numpy.inf), numpy.inf]
            mean_std = numpy.zeros((2, 1, 1))
            mean_std[1] = 1.
            actual = numpy.empty((1, len(x)), numpy.float32)
            truncnorm.set_poes(mean_std, x[None, :], phi, actual)
            exact = [truncnorm._truncnorm_sf(phi, tmax, v) for v in x]
            aac(actual[0], exact, atol=1e-8, rtol=1e-5)
            self.assertTrue((actual[0, x > tmax] == 0.).all())
            # NaN is not ordered, so it is checked alone
            actual = numpy.empty((1, 1), numpy.float32)
            truncnorm.set_poes(mean_std, numpy.array([[numpy.nan]]), phi,
                               actual)
            aac(actual[0, 0], truncnorm._truncnorm_sf(phi, tmax, numpy.nan),
                atol=1e-8, rtol=1e-5)

    def test_tables(self):
        # the PoEs interpolated from the tables agree with the direct
        # computation when sigma is constant and the rows are many
        rng = numpy.random.default_rng(42)
        M, L1, N = 3, 27, 5000
        ll = numpy.sort(rng.uniform(-6, 2, (M, L1)), axis=1)
        ms = numpy.empty((2, M, N))
        ms[0] = rng.uniform(-9, 0, (M, N))
        ms[1] = rng.uniform(.3, 1., M)[:, None]  # constant per IMT
        phi = stats.ndtr(5.)
        tabs = truncnorm.build_tabs(ms[:, None], ll, phi)
        self.assertTrue(tabs[4].all())
        tabbed = numpy.empty((N, M * L1), numpy.float32)
        direct = numpy.empty((N, M * L1), numpy.float32)
        truncnorm.set_poes(ms, ll, phi, tabbed, tabs)
        truncnorm.set_poes(ms, ll, phi, direct)
        aac(tabbed, direct, atol=1e-6)
        # sigma varying over the rows of IMT 0: no table for IMT 0 only
        ms[1, 0] = rng.uniform(.3, 1., N)
        ok = truncnorm.build_tabs(ms[:, None], ll, phi)[4]
        numpy.testing.assert_array_equal(ok, [[False, True, True]])
        # truncation too low for the table: no table
        self.assertIsNone(
            truncnorm.build_tabs(ms[:, None], ll, stats.ndtr(2.)))
