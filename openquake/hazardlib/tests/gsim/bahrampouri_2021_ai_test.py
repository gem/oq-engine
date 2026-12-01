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
    _ray_backarc_fraction,
)

# Discrepency percentages to be applied to all tests
MEAN_DISCREP = 0.1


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


class VolcanicPathTracingTestCase(unittest.TestCase):
    """
    Unit tests for the forearc/backarc path split used by the Bahrampouri
    et al. 2021 GMMs. Coordinates are picked so each case exercises one
    geometric branch of :func:`_compute_volcanic_distances`.
    """

    def test_both_points_backarc_no_crossing(self):
        # Source and site both well west of the Honshu arc (west of 138E).
        ctx = _make_ctx(hypo_lon=[135.0], hypo_lat=[35.0],
                        lon=[130.0], lat=[33.5],
                        rrup=[600.0])
        rrup_f, rrup_b, cm, ck = _compute_volcanic_distances(ctx)
        self.assertEqual(cm[0], 0)
        self.assertAlmostEqual(rrup_f[0], 0.0, places=6)
        self.assertGreater(rrup_b[0], 0.0)

    def test_both_points_forearc_no_crossing(self):
        # Source and site both east of the Honshu arc.
        ctx = _make_ctx(hypo_lon=[143.0], hypo_lat=[37.0],
                        lon=[145.0], lat=[38.0],
                        rrup=[200.0])
        rrup_f, rrup_b, cm, ck = _compute_volcanic_distances(ctx)
        self.assertEqual(cm[0], 0)
        self.assertAlmostEqual(rrup_b[0], 0.0, places=6)
        self.assertGreater(rrup_f[0], 0.0)

    def test_path_crosses_honshu_front(self):
        # Hypocenter east (forearc) and site west (backarc) of the arc at
        # latitude ~38N; the ray crosses the Honshu front once.
        ctx = _make_ctx(hypo_lon=[144.0], hypo_lat=[38.0],
                        lon=[138.0], lat=[37.0],
                        rrup=[500.0])
        rrup_f, rrup_b, cm, ck = _compute_volcanic_distances(ctx)
        self.assertEqual(cm[0], 1)
        self.assertGreater(rrup_f[0], 0.0)
        self.assertGreater(rrup_b[0], 0.0)

    def test_path_split_sums_to_rrup(self):
        # When the path crosses the arc, Rrup_f + Rrup_b must equal Rrup.
        ctx = _make_ctx(hypo_lon=[147.0], hypo_lat=[43.5],
                        lon=[140.0], lat=[41.0],
                        rrup=[850.0])
        rrup_f, rrup_b, cm, ck = _compute_volcanic_distances(ctx)
        self.assertEqual(cm[0], 1)
        self.assertAlmostEqual(rrup_f[0] + rrup_b[0], ctx.rrup[0], places=6)

    def test_kyushu_crossing_sets_ck(self):
        # Path across the Kyushu arc near latitude 31N sets Ck=1.
        ctx = _make_ctx(hypo_lon=[127.5], hypo_lat=[31.5],
                        lon=[131.0], lat=[32.0],
                        rrup=[450.0])
        rrup_f, rrup_b, cm, ck = _compute_volcanic_distances(ctx)
        self.assertEqual(ck[0], 1)

    def test_vectorized_matches_per_row(self):
        # The vectorized call on N rows must match N independent one-row
        # calls on the same inputs.
        rng = np.random.default_rng(42)
        n = 8
        hypo_lon = rng.uniform(130.0, 147.0, n)
        hypo_lat = rng.uniform(28.0, 44.0, n)
        lon = rng.uniform(130.0, 147.0, n)
        lat = rng.uniform(28.0, 44.0, n)
        rrup = rng.uniform(50.0, 500.0, n)
        batch = _compute_volcanic_distances(
            _make_ctx(hypo_lon, hypo_lat, lon, lat, rrup))
        for i in range(n):
            one = _compute_volcanic_distances(_make_ctx(
                hypo_lon[i:i+1], hypo_lat[i:i+1],
                lon[i:i+1], lat[i:i+1], rrup[i:i+1]))
            for j in range(4):
                self.assertAlmostEqual(batch[j][i], one[j][0], places=6)


class BackarcFractionTestCase(unittest.TestCase):
    """
    Numerical checks for :func:`_ray_backarc_fraction` on synthetic arcs.
    The arc is a vertical line walked north-to-south, so east is forearc
    (left) and west is backarc (right of the directed polyline).
    """

    ARC = LineString([(0.0, 10.0), (0.0, -10.0)])

    def test_symmetric_single_crossing(self):
        ray = LineString([(-5.0, 0.0), (5.0, 0.0)])
        self.assertAlmostEqual(_ray_backarc_fraction(ray, self.ARC), 0.5)

    def test_asymmetric_single_crossing(self):
        # Ray spans [-2, 6] on x-axis; 2/8 = 0.25 of its length is west (backarc).
        ray = LineString([(-2.0, 0.0), (6.0, 0.0)])
        self.assertAlmostEqual(_ray_backarc_fraction(ray, self.ARC), 0.25)

    def test_reversing_ray_preserves_fraction(self):
        # Reversing hypocenter and site must not change the backarc portion.
        ray = LineString([(-2.0, 0.0), (6.0, 0.0)])
        reversed_ray = LineString(list(ray.coords)[::-1])
        self.assertAlmostEqual(
            _ray_backarc_fraction(ray, self.ARC),
            _ray_backarc_fraction(reversed_ray, self.ARC))


class BahrampouriEtAl2021IAAscTestCase(BaseGSIMTestCase):
    GSIM_CLASS = BahrampouriEtAl2021Asc
    MEAN_FILE = "BMG20/BMG20_AI_ASC_mean.csv"
    TOTAL_FILE = "BMG20/BMG20_AI_ASC_TOTAL.csv"
    INTRA_FILE = "BMG20/BMG20_AI_ASC_INTRA.csv"

    def test_all(self):
        self.check( self.MEAN_FILE, self.TOTAL_FILE,self.INTRA_FILE,  max_discrep_percentage=MEAN_DISCREP)

class BahrampouriEtAl2021IAInterTestCase(BaseGSIMTestCase):
    GSIM_CLASS = BahrampouriEtAl2021SInter

    MEAN_FILE = "BMG20/BMG20_AI_SInter_mean.csv"
    TOTAL_FILE = "BMG20/BMG20_AI_SInter_TOTAL.csv"
    INTRA_FILE = "BMG20/BMG20_AI_SInter_INTRA.csv"

    def test_all(self):
        self.check(self.MEAN_FILE, self.TOTAL_FILE, self.INTRA_FILE, max_discrep_percentage=MEAN_DISCREP)

class BahrampouriEtAl2021IATestSlabCase(BaseGSIMTestCase):
    GSIM_CLASS = BahrampouriEtAl2021SSlab

    MEAN_FILE = "BMG20/BMG20_AI_SSlab_mean.csv"
    TOTAL_FILE = "BMG20/BMG20_AI_SSlab_TOTAL.csv"
    INTRA_FILE = "BMG20/BMG20_AI_SSlab_INTRA.csv"

    def test_all(self):
        self.check(self.MEAN_FILE, self.TOTAL_FILE,self.INTRA_FILE,
                   max_discrep_percentage=MEAN_DISCREP)
