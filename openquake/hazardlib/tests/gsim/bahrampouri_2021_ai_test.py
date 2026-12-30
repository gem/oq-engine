
# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2021 GEM Foundation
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
from shapely.geometry import LineString

from openquake.hazardlib.tests.gsim.utils import BaseGSIMTestCase
from openquake.hazardlib.gsim.bahrampouri_2021 import (
    BahrampouriEtAl2021Asc,
    BahrampouriEtAl2021SInter,
    BahrampouriEtAl2021SSlab,
    _compute_volcanic_distances,
    _get_backarc_fractions,
)

# Discrepancy percentages to be applied to all tests
MAX_DISCREP = 0.1


class BahrampouriEtAl2021IAAscTestCase(BaseGSIMTestCase):
    GSIM_CLASS = BahrampouriEtAl2021Asc
    MEAN_FILE = "BMG20/BMG20_AI_ASC_MEAN.csv"
    TOTAL_FILE = "BMG20/BMG20_AI_ASC_TOTAL.csv"
    INTRA_FILE = "BMG20/BMG20_AI_ASC_INTRA.csv"

    def test_all(self):
        self.check(self.MEAN_FILE, self.TOTAL_FILE, self.INTRA_FILE,
                   max_discrep_percentage=MAX_DISCREP)


class BahrampouriEtAl2021IAInterTestCase(BaseGSIMTestCase):
    GSIM_CLASS = BahrampouriEtAl2021SInter
    MEAN_FILE = "BMG20/BMG20_AI_SInter_MEAN.csv"
    TOTAL_FILE = "BMG20/BMG20_AI_SInter_TOTAL.csv"
    INTRA_FILE = "BMG20/BMG20_AI_SInter_INTRA.csv"

    def test_all(self):
        self.check(self.MEAN_FILE, self.TOTAL_FILE, self.INTRA_FILE,
                   max_discrep_percentage=MAX_DISCREP)


class BahrampouriEtAl2021IATestSlabCase(BaseGSIMTestCase):
    GSIM_CLASS = BahrampouriEtAl2021SSlab
    MEAN_FILE = "BMG20/BMG20_AI_SSlab_MEAN.csv"
    TOTAL_FILE = "BMG20/BMG20_AI_SSlab_TOTAL.csv"
    INTRA_FILE = "BMG20/BMG20_AI_SSlab_INTRA.csv"

    def test_all(self):
        self.check(self.MEAN_FILE, self.TOTAL_FILE, self.INTRA_FILE,
                   max_discrep_percentage=MAX_DISCREP)


class VolcanicPathsTestCase(unittest.TestCase):
    """
    Tests for the forearc/backarc path split in Bahrampouri et al. 2021.
    """

    # Vertical arc walked north-to-south: west = backarc, east = forearc.
    ARC = LineString([(0.0, 10.0), (0.0, -10.0)])

    @staticmethod
    def _make_ctx(hypo_lon, hypo_lat, lon, lat, rrup):
        """
        Build a minimal context object with the fields that
        :func:`_compute_volcanic_distances` reads.
        """
        class _Ctx:
            pass

        ctx = _Ctx()
        ctx.hypo_lon = np.asarray(hypo_lon, float)
        ctx.hypo_lat = np.asarray(hypo_lat, float)
        ctx.lon = np.asarray(lon, float)
        ctx.lat = np.asarray(lat, float)
        ctx.rrup = np.asarray(rrup, float)
        return ctx

    def test_both_points_backarc_no_crossing(self):
        # Hypo and site both west of Honshu.
        ctx = self._make_ctx(hypo_lon=[135.0], hypo_lat=[35.0],
                             lon=[130.0], lat=[33.5],
                             rrup=[600.0])
        rrup_f, rrup_b, cm, ck = _compute_volcanic_distances(ctx)
        self.assertEqual(cm[0], 0)
        self.assertAlmostEqual(rrup_f[0], 0.0, places=6)
        self.assertGreater(rrup_b[0], 0.0)

    def test_both_points_forearc_no_crossing(self):
        # Hypo and site both east of Honshu.
        ctx = self._make_ctx(hypo_lon=[143.0], hypo_lat=[37.0],
                             lon=[145.0], lat=[38.0],
                             rrup=[200.0])
        rrup_f, rrup_b, cm, ck = _compute_volcanic_distances(ctx)
        self.assertEqual(cm[0], 0)
        self.assertAlmostEqual(rrup_b[0], 0.0, places=6)
        self.assertGreater(rrup_f[0], 0.0)

    def test_path_crosses_honshu_front(self):
        # Hypo east, site west -> ray crosses Honshu.
        ctx = self._make_ctx(hypo_lon=[144.0], hypo_lat=[38.0],
                             lon=[138.0], lat=[37.0],
                             rrup=[500.0])
        rrup_f, rrup_b, cm, ck = _compute_volcanic_distances(ctx)
        self.assertEqual(cm[0], 1)
        self.assertGreater(rrup_f[0], 0.0)
        self.assertGreater(rrup_b[0], 0.0)

    def test_path_split_sums_to_rrup(self):
        # Crossing path: Rrup_f + Rrup_b == Rrup.
        ctx = self._make_ctx(hypo_lon=[147.0], hypo_lat=[43.5],
                             lon=[140.0], lat=[41.0],
                             rrup=[850.0])
        rrup_f, rrup_b, cm, ck = _compute_volcanic_distances(ctx)
        self.assertEqual(cm[0], 1)
        self.assertAlmostEqual(rrup_f[0] + rrup_b[0],
                               ctx.rrup[0], places=6)

    def test_kyushu_crossing_sets_ck(self):
        # Ray across the Kyushu front sets Ck = 1.
        ctx = self._make_ctx(hypo_lon=[127.5], hypo_lat=[31.5],
                             lon=[131.0], lat=[32.0],
                             rrup=[450.0])
        rrup_f, rrup_b, cm, ck = _compute_volcanic_distances(ctx)
        self.assertEqual(ck[0], 1)

    def test_vectorized_matches_per_row(self):
        # Batched call must match per-row calls.
        rng = np.random.default_rng(42)
        n = 8
        hypo_lon = rng.uniform(130.0, 147.0, n)
        hypo_lat = rng.uniform(28.0, 44.0, n)
        lon = rng.uniform(130.0, 147.0, n)
        lat = rng.uniform(28.0, 44.0, n)
        rrup = rng.uniform(50.0, 500.0, n)
        batch = _compute_volcanic_distances(
            self._make_ctx(hypo_lon, hypo_lat, lon, lat, rrup))
        for i in range(n):
            one = _compute_volcanic_distances(self._make_ctx(
                hypo_lon[i:i+1], hypo_lat[i:i+1],
                lon[i:i+1], lat[i:i+1], rrup[i:i+1]))
            for j in range(4):
                self.assertAlmostEqual(batch[j][i], one[j][0], places=6)

    def test_ray_symmetric_single_crossing(self):
        # Ray split in half by the arc -> 0.5.
        ray = LineString([(-5.0, 0.0), (5.0, 0.0)])
        [frac] = _get_backarc_fractions([ray], self.ARC)
        self.assertAlmostEqual(frac, 0.5)

    def test_ray_asymmetric_single_crossing(self):
        # 2 of 8 units lie west of the arc -> 0.25.
        ray = LineString([(-2.0, 0.0), (6.0, 0.0)])
        [frac] = _get_backarc_fractions([ray], self.ARC)
        self.assertAlmostEqual(frac, 0.25)

    def test_ray_reversed_preserves_fraction(self):
        # Reversing the ray must not change the backarc portion.
        ray = LineString([(-2.0, 0.0), (6.0, 0.0)])
        reversed_ray = LineString(list(ray.coords)[::-1])
        self.assertAlmostEqual(
            _get_backarc_fractions([ray], self.ARC)[0],
            _get_backarc_fractions([reversed_ray], self.ARC)[0])

    def test_ray_multi_crossing_V_arc(self):
        # V-arc crossed twice; asymmetric ray so a backarc/forearc label
        # swap would change the result. Sub-segments 1.5 (backarc), 3
        # (forearc), 0.5 (backarc) -> 2/5 = 0.4. Mirrors real Honshu cases
        # where a near-N-S ray threads the polyline's east-west wobbles.
        arc = LineString([(0.0, 10.0), (3.0, -10.0), (6.0, 10.0)])
        ray = LineString([(0.0, 0.0), (5.0, 0.0)])
        [frac] = _get_backarc_fractions([ray], arc)
        self.assertAlmostEqual(frac, 0.4)
