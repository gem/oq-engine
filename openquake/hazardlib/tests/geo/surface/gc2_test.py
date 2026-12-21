# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
# The Hazard Library
# Copyright (C) 2013-2026 GEM Foundation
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
"""
Generalized coordinate systems require an additional level of testing under
a variety of fault conditions - we separate these out away from the main
fault surface testing modules
"""

import os
import unittest
import numpy
import pytest

from openquake.hazardlib.geo import (
    Mesh, Point, Line, PlanarSurface, SimpleFaultSurface, MultiSurface)
from openquake.hazardlib.geo.surface.base import (downsample_mesh,
                                                  downsample_trace)

PNT1 = Point(-64.78365, -0.45236, 0.0)
PNT2 = Point(-64.80164, -0.45236, 0.0)
PNT3 = Point(-64.90498, -0.36564, 0.0)
PNT4 = Point(-65.00000, -0.16188, 0.0)
PNT5 = Point(-65.00000,  0.00000, 0.0)

AS_ARRAY = numpy.array([[pnt.longitude, pnt.latitude, pnt.depth]
                        for pnt in [PNT1, PNT2, PNT3, PNT4, PNT5]])

PLOTTING = False


def franken_fault1(as_length, lsd, dipdir1, dipdir2, dipdir3, dipdir4):
    frankel_planes = [
        PlanarSurface.from_corner_points(
            PNT1, PNT2,
            PNT2.point_at(as_length, lsd, dipdir1),
            PNT1.point_at(as_length, lsd, dipdir1)
            ),
        PlanarSurface.from_corner_points(
            PNT2, PNT3,
            PNT3.point_at(as_length, lsd, dipdir2),
            PNT2.point_at(as_length, lsd, dipdir2)
            ),
        PlanarSurface.from_corner_points(
            PNT3, PNT4,
            PNT4.point_at(as_length, lsd, dipdir3),
            PNT3.point_at(as_length, lsd, dipdir3)
            ),
        PlanarSurface.from_corner_points(
            PNT4, PNT5,
            PNT5.point_at(as_length, lsd, dipdir4),
            PNT4.point_at(as_length, lsd, dipdir4)
            )
        ]
    return MultiSurface(frankel_planes)


def franken_fault2(as_length, lsd, dipdir1, dipdir2, dipdir3, dipdir4):
    # Test the case of a discordant Frankel plane
    # Swapping the strike of the second segment to change the dip direction
    # Also increasing the dip from 60 degrees to 75 degrees
    as_length_alt = lsd / numpy.tan(numpy.radians(75.0))

    # As a set of planes describing a concordant "Frankel Fault"
    # In the Frankel fault each segment is projected to the local dip direction
    dipdir2b = (dipdir2 + 180.) % 360.0

    frankel_discordant = [
        PlanarSurface.from_corner_points(
            PNT1, PNT2,
            PNT2.point_at(as_length, lsd, dipdir1),
            PNT1.point_at(as_length, lsd, dipdir1)
            ),
        PlanarSurface.from_corner_points(
            PNT3, PNT2,
            PNT2.point_at(as_length_alt, lsd, dipdir2b),
            PNT3.point_at(as_length_alt, lsd, dipdir2b)
            ),
        PlanarSurface.from_corner_points(
            PNT3, PNT4,
            PNT4.point_at(as_length, lsd, dipdir3),
            PNT3.point_at(as_length, lsd, dipdir3)
            ),
        PlanarSurface.from_corner_points(
            PNT4, PNT5,
            PNT5.point_at(as_length, lsd, dipdir4),
            PNT4.point_at(as_length, lsd, dipdir4)
            )
        ]
    return MultiSurface(frankel_discordant)


def _setup_peer_test_bending_fault_config():
    r"""
    The GC2 tests will be based on variations of the PEER bending fault
    test case:

    (Fault is dipping east north east
    Point 5 (-65.0, 0.0, 0.0)
        o
        |
        |
        |
        o Point 4 (-65.0, -0.16188, 0)
         \
          \
           \
            \
             \
              o Point 3 (-64.90498, -0.36564, 0.0)
               \__
                  \__
                     \__
                        \__
                           \__Point 2 (-64.80164, -0.45236, 0.0)
                              \o---o Point 1 (-64.78365, -0.45236, 0.0)
    """
    # Build separate faults
    # Get down-dip points - dipping east-noth-east
    strike1 = PNT1.azimuth(PNT2)
    dipdir1 = (strike1 + 90.) % 360.0

    strike2 = PNT2.azimuth(PNT3)
    dipdir2 = (strike2 + 90.) % 360.0

    strike3 = PNT3.azimuth(PNT4)
    dipdir3 = (strike3 + 90.) % 360.0

    strike4 = PNT4.azimuth(PNT5)
    dipdir4 = (strike4 + 90.) % 360.0

    usd = 0.0
    lsd = 12.0
    dip = 60.0
    as_length = lsd / numpy.tan(numpy.radians(dip))
    # As simple fault dipping east
    mesh_spacing = 0.5
    simple_fault1 = SimpleFaultSurface.from_fault_data(
        Line([PNT1, PNT2, PNT3, PNT4, PNT5]), usd, lsd, dip, mesh_spacing)
    return (simple_fault1,
            franken_fault1(as_length, lsd, dipdir1, dipdir2, dipdir3, dipdir4),
            franken_fault2(as_length, lsd, dipdir1, dipdir2, dipdir3, dipdir4))


SFLT1, FRANK1, FRANK2 = _setup_peer_test_bending_fault_config()


class TraceDownSamplingTestCase(unittest.TestCase):
    """
    Tests the downsampling algorithm for the Rectangular Mesh test case
    """
    def test_downsample_trace(self):
        # Use the simple fault case with a tolerance of 1.0 degree
        downsampled_trace = downsample_trace(SFLT1.mesh, 1.0)

        if PLOTTING:
            import matplotlib.pyplot as plt
            plt.plot(SFLT1.mesh.lons[0, :], SFLT1.mesh.lats[0, :], '-')
            ds = downsampled_trace
            plt.plot(ds[:, 0], ds[:, 1], 'o')
            for i_coo, coo in enumerate(zip(ds[:, 0], ds[:, 1])):
                plt.text(coo[0], coo[1], f'{i_coo}')
            plt.show()

        # Top edge of downsampled mesh should correspond to the five
        # points of the simple fault

        # Check longitudes
        numpy.testing.assert_array_almost_equal(downsampled_trace[:, 0],
                                                AS_ARRAY[:, 0],
                                                5)
        # Check latitude
        numpy.testing.assert_array_almost_equal(downsampled_trace[:, 1],
                                                AS_ARRAY[:, 1],
                                                5)
        # Check depths
        numpy.testing.assert_array_almost_equal(downsampled_trace[:, 2],
                                                AS_ARRAY[:, 2],
                                                5)


class MeshDownSamplingTestCase(unittest.TestCase):
    """
    Tests the downsample algorithm for the mesh
    """
    def test_downsample_mesh(self):
        # Use the simple fault case with a tolerance of 1.0 degree
        numpy.testing.assert_array_almost_equal(
            downsample_mesh(SFLT1.mesh, 1.0).lons[0, :],
            AS_ARRAY[:, 0],
            5)
        numpy.testing.assert_array_almost_equal(
            downsample_mesh(SFLT1.mesh, 1.0).lats[0, :],
            AS_ARRAY[:, 1],
            5)
        numpy.testing.assert_array_almost_equal(
            downsample_mesh(SFLT1.mesh, 1.0).depths[0, :],
            AS_ARRAY[:, 2],
            5)


@pytest.mark.parametrize('name,surface,flipped', [
    ('Concordant', FRANK1, [False, False, False, False]),
    ('Discordant', FRANK2, [False, True, False, False]),
])
def test_gc2_reference(name, surface, flipped):
    path = os.path.join(os.path.dirname(__file__), f'GC2Test_{name}.csv')
    lons, lats, depths, expected_t, expected_u, expected_rx, expected_ry0 = (
        numpy.genfromtxt(path, delimiter=',', unpack=True))
    mesh = Mesh(lons, lats, depths)
    t, u = surface.tor.get_tu(lons, lats)
    numpy.testing.assert_array_equal(surface.tor.flipped, flipped)
    # The archived values use the legacy GC2 implementation. MultiLine
    # projects each trace separately and uses its own trace alignment and
    # endpoint calculation. Allow 10 m across strike and 3 m along strike.
    numpy.testing.assert_allclose(t, expected_t, rtol=0, atol=0.010)
    numpy.testing.assert_allclose(u, expected_u, rtol=0, atol=0.003)
    numpy.testing.assert_allclose(
        surface.get_rx_distance(mesh), expected_rx, rtol=0, atol=0.010)
    numpy.testing.assert_allclose(
        surface.get_ry0_distance(mesh), expected_ry0, rtol=0, atol=0.003)
