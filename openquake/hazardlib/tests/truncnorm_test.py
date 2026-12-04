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
            x = numpy.sort(numpy.r_[
                -numpy.inf, numpy.arange(-10., 10., 1/128), tmax,
                numpy.nextafter(tmax, numpy.inf), numpy.inf])
            mean_std = numpy.zeros((2, 1, 1))
            mean_std[1] = 1.
            actual = truncnorm.get_poes(mean_std, x[None, :], phi)
            exact = [truncnorm._truncnorm_sf(phi, tmax, v) for v in x]
            aac(actual[0], exact, atol=1e-8, rtol=1e-5)
            self.assertTrue((actual[0, x > tmax] == 0.).all())
            # NaN is not ordered, so it is checked alone
            actual = truncnorm.get_poes(mean_std, numpy.array([[numpy.nan]]),
                                        phi)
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
        numpy.testing.assert_array_equal(tabs[1], [[0, 1, 2]])
        tabbed = numpy.empty((N, M * L1), numpy.float32)
        self.assertIs(
            truncnorm.get_poes(ms, ll, phi, out=tabbed, tabs=tabs), tabbed)
        direct = truncnorm.get_poes(ms, ll, phi)
        aac(tabbed, direct, atol=1e-6)
        # sigma varying over the rows of IMT 0: no table for IMT 0 only
        ms[1, 0] = rng.uniform(.3, 1., N)
        tabs = truncnorm.build_tabs(ms[:, None], ll, phi)
        numpy.testing.assert_array_equal(tabs[1], [[-1, 0, 1]])
        truncnorm.get_poes(ms, ll, phi, out=tabbed, tabs=tabs)
        truncnorm.get_poes(ms, ll, phi, out=direct)
        numpy.testing.assert_array_equal(tabbed[:, :L1], direct[:, :L1])
        aac(tabbed[:, L1:], direct[:, L1:], atol=1e-6)
        # truncation too low for the table: no table
        tables, indices = truncnorm.build_tabs(ms[:, None], ll, stats.ndtr(2.))
        self.assertEqual(len(tables), 0)
        self.assertEqual(indices.size, 0)

    def test_zero_level_uses_direct_computation(self):
        # A zero IML becomes -inf after taking the logarithm.
        ll = numpy.array([[-numpy.inf, 0.], [-1., 0.]])
        ms = numpy.array([[[0.], [0.]], [[1.], [1.]]])
        phi = stats.ndtr(5.)
        tabs = truncnorm.build_tabs(ms[:, None], ll, phi)
        numpy.testing.assert_array_equal(tabs[1], [[-1, 0]])
        actual = truncnorm.get_poes(ms, ll, phi, tabs=tabs)
        numpy.testing.assert_array_equal(actual[0, :2], [1., .5])
