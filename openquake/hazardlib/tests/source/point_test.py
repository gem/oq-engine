# The Hazard Library
# Copyright (C) 2012-2026 GEM Foundation
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as
# published by the Free Software Foundation, either version 3 of the
# License, or (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
import unittest
import numpy
from openquake.hazardlib.const import TRT
from openquake.hazardlib.source.point import (
    PointSource, CollapsedPointSource, calc_average, grid_point_sources)
from openquake.hazardlib.source.rupture import ParametricProbabilisticRupture
from openquake.hazardlib.mfd import TruncatedGRMFD, EvenlyDiscretizedMFD
from openquake.hazardlib.scalerel.peer import PeerMSR
from openquake.hazardlib.scalerel.wc1994 import WC1994
from openquake.hazardlib.geo import Point, PlanarSurface, NodalPlane
from openquake.hazardlib.pmf import PMF
from openquake.hazardlib.tom import PoissonTOM
from openquake.hazardlib.tests.geo.surface import \
    _planar_test_data as planar_surface_test_data
from openquake.hazardlib.tests import assert_pickleable

aac = numpy.testing.assert_allclose


def make_point_source(lon=1.2, lat=3.4, **kwargs):
    default_arguments = {
        'source_id': 'source_id', 'name': 'source name',
        'tectonic_region_type': TRT.SUBDUCTION_INTRASLAB,
        'mfd': TruncatedGRMFD(a_val=1, b_val=2, min_mag=3,
                              max_mag=5, bin_width=1),
        'location': Point(lon, lat, 5.6),
        'nodal_plane_distribution': PMF([(1, NodalPlane(1, 2, 3))]),
        'hypocenter_distribution': PMF([(1, 4)]),
        'upper_seismogenic_depth': 1.3,
        'lower_seismogenic_depth': 4.9,
        'magnitude_scaling_relationship': PeerMSR(),
        'rupture_aspect_ratio': 1.333,
        'rupture_mesh_spacing': 1.234,
        'temporal_occurrence_model': PoissonTOM(50.)
    }
    default_arguments.update(kwargs)
    kwargs = default_arguments
    ps = PointSource(**kwargs)
    assert_pickleable(ps)
    return ps


class PointSourceCreationTestCase(unittest.TestCase):
    def make_point_source(self, **kwargs):
        source = make_point_source(**kwargs)
        for key in kwargs:
            self.assertIs(getattr(source, key), kwargs[key])

    def assert_failed_creation(self, exc, msg, **kwargs):
        with self.assertRaises(exc) as ae:
            self.make_point_source(**kwargs)
        self.assertEqual(str(ae.exception), msg)

    def test_non_positive_rupture_mesh_spacing(self):
        msg = 'rupture mesh spacing must be positive'
        self.assert_failed_creation(ValueError, msg, rupture_mesh_spacing=-0.1)
        self.assert_failed_creation(ValueError, msg, rupture_mesh_spacing=0)

    def test_lower_depth_above_upper_depth(self):
        self.assert_failed_creation(
            ValueError,
            'lower seismogenic depth must be below upper seismogenic depth',
            upper_seismogenic_depth=10, lower_seismogenic_depth=8)

    def test_lower_depth_equal_to_upper_depth(self):
        self.assert_failed_creation(
            ValueError,
            'lower seismogenic depth must be below upper seismogenic depth',
            upper_seismogenic_depth=10, lower_seismogenic_depth=10)

    def test_upper_depth_inside_topo_range(self):
        self.assert_failed_creation(
            ValueError,
            "Upper seismogenic depth must be greater than the maximum "
            "elevation on Earth's surface (-8.848 km)",
            upper_seismogenic_depth=-10)

    def test_hypocenter_depth_out_of_seismogenic_layer(self):
        self.assert_failed_creation(
            ValueError,
            "source_id='source_id' depth=8.001 is below "
            "lower_seismogenic_depth=8",
            upper_seismogenic_depth=3, lower_seismogenic_depth=8,
            hypocenter_distribution=PMF([(0.3, 4), (0.7, 8.001)]))

    def test_negative_aspect_ratio(self):
        self.assert_failed_creation(
            ValueError,
            'rupture aspect ratio must be positive',
            rupture_aspect_ratio=-1)

    def test_zero_aspect_ratio(self):
        self.assert_failed_creation(
            ValueError,
            'rupture aspect ratio must be positive',
            rupture_aspect_ratio=0)

    def test_successfull_creation(self):
        self.make_point_source()

    def test_upper_depth_topo(self):
        self.make_point_source(upper_seismogenic_depth=-2)


class PointSourceIterRupturesTestCase(unittest.TestCase):
    def _get_rupture(self, min_mag, max_mag, hypocenter_depth,
                     aspect_ratio, dip, rupture_mesh_spacing,
                     upper_seismogenic_depth=2,
                     lower_seismogenic_depth=16):
        source_id = name = 'test-source'
        trt = TRT.ACTIVE_SHALLOW_CRUST
        mfd = TruncatedGRMFD(a_val=2, b_val=1, min_mag=min_mag,
                             max_mag=max_mag, bin_width=1)
        location = Point(0, 0)
        nodal_plane = NodalPlane(strike=45, dip=dip, rake=-123.23)
        nodal_plane_distribution = PMF([(1, nodal_plane)])
        hypocenter_distribution = PMF([(1, hypocenter_depth)])
        magnitude_scaling_relationship = PeerMSR()
        rupture_aspect_ratio = aspect_ratio
        tom = PoissonTOM(time_span=50)
        point_source = PointSource(
            source_id, name, trt, mfd, rupture_mesh_spacing,
            magnitude_scaling_relationship, rupture_aspect_ratio, tom,
            upper_seismogenic_depth, lower_seismogenic_depth,
            location, nodal_plane_distribution, hypocenter_distribution
        )
        ruptures = list(point_source.iter_ruptures())
        self.assertEqual(len(ruptures), 1)
        [rupture] = ruptures
        self.assertIs(rupture.temporal_occurrence_model, tom)
        self.assertIs(rupture.tectonic_region_type, trt)
        self.assertEqual(rupture.rake, nodal_plane.rake)
        self.assertIsInstance(rupture.surface, PlanarSurface)
        return rupture

    def _check_dimensions(self, surface, length, width, delta=1e-3):
        length_top = surface.top_left.distance(surface.top_right)
        length_bottom = surface.bottom_left.distance(surface.bottom_right)
        self.assertAlmostEqual(length_top, length_bottom, delta=delta)
        self.assertAlmostEqual(length_top, length, delta=delta)

        width_left = surface.top_left.distance(surface.bottom_left)
        width_right = surface.top_right.distance(surface.bottom_right)
        self.assertAlmostEqual(width_left, width_right, delta=delta)
        self.assertAlmostEqual(width_right, width, delta=delta)
        self.assertAlmostEqual(width, surface.array.wlr[0], delta=delta)
        self.assertAlmostEqual(length, surface.array.wlr[1], delta=delta)

    def test_1_rupture_is_inside(self):
        rupture = self._get_rupture(min_mag=5., max_mag=6.,
                                    hypocenter_depth=8.,
                                    aspect_ratio=1., dip=30.,
                                    rupture_mesh_spacing=1.)
        self.assertEqual(rupture.mag, 5.5)
        self.assertEqual(rupture.hypocenter, Point(0, 0, 8))
        self.assertAlmostEqual(rupture.occurrence_rate, 0.0009)

        surface = rupture.surface
        self._check_dimensions(surface, 5.623413252, 5.623413252, delta=0.01)
        self.assertAlmostEqual(0, surface.top_left.distance(Point(
            -0.0333647435005, -0.00239548066924, 6.59414668702
        )), places=5)
        self.assertAlmostEqual(0, surface.top_right.distance(Point(
            0.00239548107539, 0.0333647434713, 6.59414668702
        )), places=5)
        self.assertAlmostEqual(0, surface.bottom_left.distance(Point(
            -0.00239548107539, -0.0333647434713, 9.40585331298
        )), places=5)
        self.assertAlmostEqual(0, surface.bottom_right.distance(Point(
            0.0333647435005, 0.00239548066924, 9.40585331298
        )), places=5)

    def test_2_rupture_shallower_than_upper_seismogenic_depth(self):
        rupture = self._get_rupture(min_mag=5., max_mag=6.,
                                    hypocenter_depth=3.,
                                    aspect_ratio=1., dip=30.,
                                    rupture_mesh_spacing=10.)
        self.assertEqual(rupture.mag, 5.5)
        self.assertEqual(rupture.hypocenter, Point(0, 0, 3))
        self.assertAlmostEqual(rupture.occurrence_rate, 0.0009)

        surface = rupture.surface
        self._check_dimensions(surface, 5.623413252, 5.623413252, delta=0.01)
        self.assertAlmostEqual(0, surface.top_left.distance(Point(
            -0.0288945127134, -0.0068657114195, 2.0
        )), places=5)
        self.assertAlmostEqual(0, surface.top_right.distance(Point(
            0.00686571229256, 0.028894512506, 2.0
        )), places=5)
        self.assertAlmostEqual(0, surface.bottom_left.distance(Point(
            0.00207475040284, -0.0378349743787, 4.81170662595
        )), places=5)
        self.assertAlmostEqual(0, surface.bottom_right.distance(Point(
            0.0378349744035, -0.00207474995049, 4.81170662595
        )), places=5)

    def test_3_rupture_deeper_than_lower_seismogenic_depth(self):
        rupture = self._get_rupture(min_mag=5., max_mag=6.,
                                    hypocenter_depth=15.,
                                    aspect_ratio=1., dip=30.,
                                    rupture_mesh_spacing=10.)
        self.assertEqual(rupture.hypocenter, Point(0, 0, 15))

        surface = rupture.surface
        self._check_dimensions(surface, 5.623413252, 5.623413252, delta=0.02)
        self.assertAlmostEqual(0, surface.top_left.distance(Point(
            -0.0378349744035, 0.00207474995049, 13.188293374
        )), places=5)
        self.assertAlmostEqual(0, surface.top_right.distance(Point(
            -0.00207475040284, 0.0378349743787, 13.188293374
        )), places=5)
        self.assertAlmostEqual(0, surface.bottom_left.distance(Point(
            -0.00686571229256, -0.028894512506, 16.0
        )), places=5)
        self.assertAlmostEqual(0, surface.bottom_right.distance(Point(
            0.0288945127134, 0.0068657114195, 16.0
        )), places=5)

    def test_4_rupture_wider_than_seismogenic_layer(self):
        rupture = self._get_rupture(min_mag=7., max_mag=8.,
                                    hypocenter_depth=9.,
                                    aspect_ratio=1., dip=30.,
                                    rupture_mesh_spacing=10.)
        self.assertEqual(rupture.mag, 7.5)
        self.assertEqual(rupture.hypocenter, Point(0, 0, 9))

        surface = rupture.surface
        # in this test we need to increase the tolerance because the rupture
        # created is rather big and float imprecision starts to be noticeable
        self._check_dimensions(surface, 112.93848786315641, 28, delta=0.2)

        self.assertAlmostEqual(0, surface.top_left.distance(Point(
            -0.436201680751, -0.281993828512, 2.0
        )), delta=0.003)  # actual to expected distance is 296 cm
        self.assertAlmostEqual(0, surface.top_right.distance(Point(
            0.282002000777, 0.43619639753, 2.0
        )), delta=0.003)  # 52 cm
        self.assertAlmostEqual(0, surface.bottom_left.distance(Point(
            -0.282002000777, -0.43619639753, 16.0
        )), delta=0.003)  # 133 cm
        self.assertAlmostEqual(0, surface.bottom_right.distance(Point(
            0.436201680751, 0.281993828512, 16.0
        )), delta=0.003)  # 23 cm

    def test_5_vertical_rupture(self):
        rupture = self._get_rupture(min_mag=5., max_mag=6.,
                                    hypocenter_depth=9.,
                                    aspect_ratio=2., dip=90.,
                                    rupture_mesh_spacing=4.)
        self.assertEqual(rupture.hypocenter, Point(0, 0, 9))

        surface = rupture.surface
        self._check_dimensions(surface, 7.9527072876705063, 3.9763536438352536,
                               delta=0.02)

        self.assertAlmostEqual(0, surface.top_left.distance(Point(
            -0.0252862987308, -0.0252862962683, 7.01182317808
        )), places=5)
        self.assertAlmostEqual(0, surface.top_right.distance(Point(
            0.0252862987308, 0.0252862962683, 7.01182317808
        )), places=5)
        self.assertAlmostEqual(0, surface.bottom_left.distance(Point(
            -0.0252862987308, -0.0252862962683, 10.9881768219
        )), places=5)
        self.assertAlmostEqual(0, surface.bottom_right.distance(Point(
            0.0252862987308, 0.0252862962683, 10.9881768219
        )), places=5)

    def test_7_many_ruptures(self):
        source_id = name = 'test7-source'
        trt = TRT.VOLCANIC
        mag1 = 4.5
        mag2 = 5.5
        mag1_rate = 9e-3
        mag2_rate = 9e-4
        hypocenter1 = 9.0
        hypocenter2 = 10.0
        hypocenter1_weight = 0.8
        hypocenter2_weight = 0.2
        nodalplane1 = NodalPlane(strike=45, dip=90, rake=0)
        nodalplane2 = NodalPlane(strike=0, dip=45, rake=10)
        nodalplane1_weight = 0.3
        nodalplane2_weight = 0.7
        upper_seismogenic_depth = 2
        lower_seismogenic_depth = 16
        rupture_aspect_ratio = 2
        rupture_mesh_spacing = 0.5
        location = Point(0, 0)
        magnitude_scaling_relationship = PeerMSR()
        tom = PoissonTOM(time_span=50)

        mfd = EvenlyDiscretizedMFD(min_mag=mag1, bin_width=(mag2 - mag1),
                                   occurrence_rates=[mag1_rate, mag2_rate])
        nodal_plane_distribution = PMF([(nodalplane1_weight, nodalplane1),
                                        (nodalplane2_weight, nodalplane2)])
        hypocenter_distribution = PMF([(hypocenter1_weight, hypocenter1),
                                       (hypocenter2_weight, hypocenter2)])
        point_source = PointSource(
            source_id, name, trt, mfd, rupture_mesh_spacing,
            magnitude_scaling_relationship, rupture_aspect_ratio, tom,
            upper_seismogenic_depth, lower_seismogenic_depth,
            location, nodal_plane_distribution, hypocenter_distribution
        )
        actual_ruptures = list(point_source.iter_ruptures())
        self.assertEqual(len(actual_ruptures),
                         point_source.num_ruptures)
        expected_ruptures = {
            (mag1, nodalplane1.rake, hypocenter1): (
                # probabilistic rupture's occurrence rate
                9e-3 * 0.3 * 0.8,
                # rupture surface corners
                planar_surface_test_data.TEST_7_RUPTURE_1_CORNERS
            ),
            (mag2, nodalplane1.rake, hypocenter1): (
                9e-4 * 0.3 * 0.8,
                planar_surface_test_data.TEST_7_RUPTURE_2_CORNERS
            ),
            (mag1, nodalplane2.rake, hypocenter1): (
                9e-3 * 0.7 * 0.8,
                planar_surface_test_data.TEST_7_RUPTURE_3_CORNERS
            ),
            (mag2, nodalplane2.rake, hypocenter1): (
                9e-4 * 0.7 * 0.8,
                planar_surface_test_data.TEST_7_RUPTURE_4_CORNERS
            ),
            (mag1, nodalplane1.rake, hypocenter2): (
                9e-3 * 0.3 * 0.2,
                planar_surface_test_data.TEST_7_RUPTURE_5_CORNERS
            ),
            (mag2, nodalplane1.rake, hypocenter2): (
                9e-4 * 0.3 * 0.2,
                planar_surface_test_data.TEST_7_RUPTURE_6_CORNERS
            ),
            (mag1, nodalplane2.rake, hypocenter2): (
                9e-3 * 0.7 * 0.2,
                planar_surface_test_data.TEST_7_RUPTURE_7_CORNERS
            ),
            (mag2, nodalplane2.rake, hypocenter2): (
                9e-4 * 0.7 * 0.2,
                planar_surface_test_data.TEST_7_RUPTURE_8_CORNERS
            )
        }
        self._check(actual_ruptures, expected_ruptures, point_source)

    def _check(self, actual_ruptures, expected_ruptures, point_source):
        tom = point_source.temporal_occurrence_model
        trt = point_source.tectonic_region_type
        for actual_rupture in actual_ruptures:
            expected_occurrence_rate, expected_corners = expected_ruptures[
                (actual_rupture.mag, actual_rupture.rake,
                 actual_rupture.hypocenter.depth)
            ]
            self.assertTrue(isinstance(actual_rupture,
                                       ParametricProbabilisticRupture))
            self.assertAlmostEqual(actual_rupture.occurrence_rate,
                                   expected_occurrence_rate)
            self.assertIs(actual_rupture.temporal_occurrence_model, tom)
            self.assertEqual(actual_rupture.tectonic_region_type, trt)
            surface = actual_rupture.surface

            tl, tr, br, bl = expected_corners
            self.assertEqual(tl, surface.top_left)
            self.assertEqual(tr, surface.top_right)
            self.assertEqual(bl, surface.bottom_left)
            self.assertEqual(br, surface.bottom_right)

        # check iruptures
        iruptures = list(point_source.iruptures())
        self.assertEqual([pr.hypocenter.depth for pr in iruptures],
                         [9.2, 9.2])  # weighted mean between 9 and 10

    def test_high_magnitude(self):
        rupture = self._get_rupture(min_mag=9., max_mag=10.,
                                    hypocenter_depth=8.,
                                    aspect_ratio=1., dip=90.,
                                    rupture_mesh_spacing=1.)
        self.assertEqual(rupture.mag, 9.5)
        rupture = self._get_rupture(min_mag=9., max_mag=10.,
                                    hypocenter_depth=40.,
                                    aspect_ratio=1., dip=90.,
                                    rupture_mesh_spacing=1.,
                                    upper_seismogenic_depth=0.,
                                    lower_seismogenic_depth=150.)
        self.assertEqual(rupture.mag, 9.5)

    def test_rupture_close_to_south_pole(self):
        # data taken from real example and causing "surface's angles are not
        # right" error
        mfd = EvenlyDiscretizedMFD(
            min_mag=5., bin_width=0.1, occurrence_rates=[2.180e-07]
        )
        nodal_plane_dist = PMF([(1., NodalPlane(135., 20., 90.))])
        src = PointSource(
            source_id='1', name='pnt', tectonic_region_type='asc',
            mfd=mfd, rupture_mesh_spacing=1,
            magnitude_scaling_relationship=WC1994(),
            rupture_aspect_ratio=1.,
            temporal_occurrence_model=PoissonTOM(50.),
            upper_seismogenic_depth=0, lower_seismogenic_depth=26,
            location=Point(-165.125, -83.600),
            nodal_plane_distribution=nodal_plane_dist,
            hypocenter_distribution=PMF([(1., 9.)]))
        ruptures = list(src.iter_ruptures())
        self.assertEqual(len(ruptures), 1)


class PointSourceMaxRupProjRadiusTestCase(unittest.TestCase):
    def test(self):
        mfd = TruncatedGRMFD(a_val=1, b_val=2, min_mag=3,
                             max_mag=5, bin_width=1)
        np_dist = PMF([(0.5, NodalPlane(1, 20, 3)),
                       (0.5, NodalPlane(2, 2, 4))])
        source = make_point_source(nodal_plane_distribution=np_dist, mfd=mfd)
        radii = source._get_rupture_projection_radii()
        self.assertAlmostEqual(radii[-1], 1.2830362)
        self.assertFalse(hasattr(source, 'radius'))

        mfd = TruncatedGRMFD(a_val=1, b_val=2, min_mag=5,
                             max_mag=6, bin_width=1)
        np_dist = PMF([(0.5, NodalPlane(1, 40, 3)),
                       (0.5, NodalPlane(2, 30, 4))])
        source = make_point_source(nodal_plane_distribution=np_dist, mfd=mfd)
        radii = source._get_rupture_projection_radii()
        self.assertAlmostEqual(radii[-1], 3.8712214)
        self.assertFalse(hasattr(source, 'radius'))


class CollapsedPointSourceTestCase(unittest.TestCase):
    def test(self):
        ps1 = make_point_source(lon=1.2, lat=3.4)
        ps2 = make_point_source(
            lon=1.3, lat=3.4, hypocenter_distribution=PMF([(.5, 4), (.5, 3)]))
        aac(ps1.get_annual_occurrence_rates(),
            [(3.5, 9.9e-06), (4.5, 9.9e-08)])
        aac(ps2.get_annual_occurrence_rates(),
            [(3.5, 9.9e-06), (4.5, 9.9e-08)])
        cps = CollapsedPointSource('1', [ps1, ps2])
        aac(cps.location.x, 1.25)
        aac(cps.location.y, 3.4)
        aac(cps.location.z, 3.75)
        rates = cps.get_annual_occurrence_rates()
        aac(rates, [(3.5, 1.98e-05), (4.5, 1.98e-07)])
        aac(ps1.num_ruptures, 2)
        aac(ps2.num_ruptures, 4)
        aac(cps.num_ruptures, 6)
        self.assertEqual(cps.count_num_nphc(), 3)
        cps._update_pointsources([ps1])
        self.assertEqual(cps.count_num_nphc(), 1)

    def test_preserves_scaling_rate(self):
        ps1 = make_point_source()
        ps2 = make_point_source(lon=1.3)
        ps1.scaling_rate = 2
        ps2.scaling_rate = 3
        cps = CollapsedPointSource('1', [ps1, ps2])
        aac(cps.get_annual_occurrence_rates(),
            [(3.5, 4.95e-05), (4.5, 4.95e-07)])

    def test_close_blocks_keep_individual_rates(self):
        ps1 = make_point_source(
            mfd=EvenlyDiscretizedMFD(5, 1, [1]))
        ps2 = make_point_source(
            mfd=EvenlyDiscretizedMFD(5, 1, [3]))
        cps = CollapsedPointSource('1', [ps1, ps2])
        [planar] = cps.get_planar()[5]
        aac(planar.wlr[:, 2], [.25, .75])
        rate = dict(cps.get_annual_occurrence_rates())[5]
        aac(rate * planar.wlr[:, 2], [1., 3.])

    def test_get_planar(self):
        # the planes are the same as building them one source at the time;
        # the sources have different magnitudes, planes and hypocenters
        npd = PMF([(.4, NodalPlane(350, 60, 0)), (.6, NodalPlane(10, 90, 90))])
        srcs = [
            make_point_source(mfd=EvenlyDiscretizedMFD(5, 1, [3, 2, 1])),
            make_point_source(
                lon=1.3, mfd=EvenlyDiscretizedMFD(6, 1, [4, 2]),
                nodal_plane_distribution=npd),
            make_point_source(
                lon=1.4, mfd=EvenlyDiscretizedMFD(5, 1, [2, 1]),
                nodal_plane_distribution=npd,
                hypocenter_distribution=PMF([(.5, 4), (.5, 3)]))]
        cps = CollapsedPointSource('1', srcs)
        total = dict(cps.get_annual_occurrence_rates())
        for shift_hypo in (False, True):
            for mags in (None, {5}, {5, 7}, {7}):
                dic = cps.get_planar(shift_hypo, mags=mags)
                self.assertEqual(set(dic), mags or {5, 6, 7})
                expected = {mag: [] for mag in dic}
                for src in cps.pointsources:
                    rates = dict(src.get_annual_occurrence_rates())
                    for mag, [pla] in src.get_planar(shift_hypo).items():
                        if mag in dic:
                            pla.wlr[:, 2] *= rates[mag] / total[mag]
                            expected[mag].append(pla)
                for mag, [planar] in dic.items():
                    exp = numpy.concatenate(expected[mag])
                    for name in exp.dtype.names:
                        numpy.testing.assert_array_equal(
                            planar[name], exp[name])
                    aac(planar.wlr[:, 2].sum(), 1.)
        self.assertEqual(cps.get_planar(mags={9}), {})

    def test_rate_weights_nodal_plane_average(self):
        ps1 = make_point_source(
            mfd=EvenlyDiscretizedMFD(5, 1, [1]),
            nodal_plane_distribution=PMF([(1, NodalPlane(350, 90, 0))]))
        ps2 = make_point_source(
            mfd=EvenlyDiscretizedMFD(5, 1, [3]),
            nodal_plane_distribution=PMF([(1, NodalPlane(10, 90, 0))]))
        average = calc_average([ps1, ps2])
        self.assertAlmostEqual(average['strike'], 5., delta=.1)

    def test_circular_strike_average(self):
        ps1 = make_point_source(
            mfd=EvenlyDiscretizedMFD(5, 1, [1]),
            nodal_plane_distribution=PMF([(1, NodalPlane(359, 90, 0))]))
        ps2 = make_point_source(
            mfd=EvenlyDiscretizedMFD(5, 1, [1]),
            nodal_plane_distribution=PMF([(1, NodalPlane(1, 90, 0))]))
        average = calc_average([ps1, ps2])
        self.assertAlmostEqual(average['strike'], 0.)

    def test_single_source_nodal_plane_average(self):
        # nodal planes of the padding sources in the ARB model; the
        # arithmetic means would give strike=155 and rake=-40.5
        npd = PMF([(.45, NodalPlane(130, 45, -90)),
                   (.25, NodalPlane(300, 55, -90)),
                   (.05, NodalPlane(100, 40, 90)),
                   (.15, NodalPlane(30, 80, 0)),
                   (.10, NodalPlane(120, 80, 180))])
        ps = make_point_source(nodal_plane_distribution=npd)
        average = calc_average([ps])
        aac([average['strike'], average['dip'], average['rake']],
            [105.3, 56., -85.6], atol=.1)
        # the averaged plane is the one used for the far sites
        for rup in ps.iruptures():
            aac(rup.rake, -85.6, atol=.1)

    def test_ambiguous_strike_average(self):
        ps = make_point_source(
            nodal_plane_distribution=PMF([
                (.5, NodalPlane(10, 90, 0)),
                (.5, NodalPlane(190, 90, 0))]))
        average = calc_average([ps])
        self.assertAlmostEqual(average['strike'], 100.)

    def test_does_not_mix_msrs_when_gridding(self):
        ps1 = make_point_source(
            lon=0, lat=0, magnitude_scaling_relationship=PeerMSR())
        ps2 = make_point_source(
            lon=.01, lat=.01,
            magnitude_scaling_relationship=WC1994())
        ps1.grp_id = ps2.grp_id = 0
        out = grid_point_sources([ps1, ps2], 50)
        self.assertEqual(len(out), 2)
        self.assertTrue(all(src.code == b'P' for src in out))

    def test_gridding_keeps_scalar_aspect_ratios_together(self):
        ps1 = make_point_source(
            lon=0, lat=0, rupture_aspect_ratio=1.)
        ps2 = make_point_source(
            lon=.01, lat=.01, rupture_aspect_ratio=2.)
        ps1.grp_id = ps2.grp_id = 0
        out = grid_point_sources([ps1, ps2], 50)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].code, b'p')

    def test_far_away_source_does_not_change_the_collapsing(self):
        # the cells of the grid must depend on the position of the points
        # only, otherwise adding a padding source far away would change
        # the collapsing of the nearby points
        srcs = [make_point_source(source_id='ps%d' % i, lon=13.4 + .1 * i,
                                  lat=8. + .1 * i) for i in range(8)]
        for src in srcs:
            src.grp_id = 0
        out1 = grid_point_sources(srcs, 50)
        # a padding source 800 km away, in the same group
        far = make_point_source(source_id='padding', lon=4.1, lat=3.4)
        far.grp_id = 0
        out2 = grid_point_sources(srcs + [far], 50)
        self.assertEqual(len(out2), len(out1) + 1)
        for src1, src2 in zip(out1, out2):
            self.assertEqual(src1.source_id, src2.source_id)
            self.assertEqual(src1.code, src2.code)
            self.assertAlmostEqual(src1.location.x, src2.location.x)
            self.assertAlmostEqual(src1.location.y, src2.location.y)

    def test_antimeridian(self):
        # with these rates the weighted average of the longitudes is
        # 180.00000000000003 in absolute value, outside the valid range;
        # it happened in Alaska with ps_grid_spacing=15
        for lon in (-180., 180.):
            ps1 = make_point_source(
                lon=lon, lat=52., mfd=EvenlyDiscretizedMFD(5, 1, [.003]))
            ps2 = make_point_source(
                lon=lon, lat=52.1, mfd=EvenlyDiscretizedMFD(5, 1, [.011]))
            cps = CollapsedPointSource('1', [ps1, ps2])
            self.assertEqual(cps.location.x, lon)


class PointSourceDipFracsTestCase(unittest.TestCase):

    def test_mean_planar(self):
        hdd = PMF([(.25, 2.), (.75, 4.)])
        hdd.hypo_dip_fracs = (.25, .75)
        npd = PMF([(.5, NodalPlane(0, 40, 90)),
                   (.5, NodalPlane(0, 80, 90))])
        src = make_point_source(hypocenter_distribution=hdd,
                                nodal_plane_distribution=npd)
        expected = src.restrict(NodalPlane(0, 60, 90), 3.5, .625)
        means = src.get_planar(iruptures=True)
        for mag, [pla] in expected.get_planar().items():
            [mean] = means[mag]
            aac(mean.hypo, pla.hypo)
            aac(mean.corners, pla.corners)
            aac(mean.wlr, pla.wlr)
        self.assertEqual(len(src.get_planar()[3.5][0]), 4)

    def test_stored(self):
        # hypo_dip_fracs tuple is stored as-is on the source
        hd = PMF([(0.25, 5), (0.5, 10), (0.25, 15)])
        hd.hypo_dip_fracs = (0.5, 2 / 3, 0.75)
        src = make_point_source(
            upper_seismogenic_depth=0, lower_seismogenic_depth=20,
            hypocenter_distribution=hd,
            nodal_plane_distribution=PMF([(1, NodalPlane(0, 60, 90))]))
        self.assertEqual(src.hypo_dip_fracs, (0.5, 2 / 3, 0.75))

    def test_dip_frac_shifts_planar(self):
        # Varying fracs per depth must produce different rupture corners
        # than the default centroid placement (0.5)
        hdd = PMF([(0.25, 5), (0.5, 10), (0.25, 15)])
        hdd_off = PMF([(0.25, 5), (0.5, 10), (0.25, 15)])
        hdd_off.hypo_dip_fracs = (0.5, 2 / 3, 0.75)
        kwargs = dict(upper_seismogenic_depth=0, lower_seismogenic_depth=20,
                      nodal_plane_distribution=PMF([(1, NodalPlane(0, 60, 90))]))
        src_cen = make_point_source(hypocenter_distribution=hdd, **kwargs)
        src_off = make_point_source(hypocenter_distribution=hdd_off, **kwargs)
        pla_cen = list(src_cen.get_planar().values())[0][0]
        pla_off = list(src_off.get_planar().values())[0][0]
        self.assertFalse(numpy.array_equal(pla_cen, pla_off))


class PointSourceModifyLSDTestCase(unittest.TestCase):

    def test_lsd_shrink_filters_and_renormalises_hypos(self):
        hdd = PMF([(0.2, 4.0), (0.5, 8.0), (0.3, 12.0)])
        hdd.hypo_dip_fracs = (0.5, 0.6, 0.7)
        src = make_point_source(
            upper_seismogenic_depth=0.0, lower_seismogenic_depth=15.0,
            hypocenter_distribution=hdd,
            nodal_plane_distribution=PMF([(1, NodalPlane(0, 60, 90))]))
        src.modify_set_lower_seismogenic_depth(10.0)
        data = src.hypocenter_distribution.data
        self.assertEqual([d for _, d in data], [4.0, 8.0])
        self.assertAlmostEqual(data[0][0], 0.2 / 0.7)
        self.assertEqual(src.hypo_dip_fracs, (0.5, 0.6))
