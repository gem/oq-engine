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

"""
Module :mod:`openquake.hazardlib.geo.mesh` defines classes :class:`Mesh` and
its subclass :class:`RectangularMesh`.
"""

from openquake.hazardlib.geo import utils as geo_utils
from openquake.hazardlib.geo._geometry import (
    F32 as F32,
    _rect_jb_distances as _rect_jb_distances,
    _cross as _cross,
    Mesh as Mesh,
    RectangularMesh as RectangularMesh,
)
from openquake.hazardlib.geo._mesh_utils import (
    reduce1d as reduce1d,
    reduce2d as reduce2d,
    sqrt as sqrt,
    _weighted_angle_terms as _weighted_angle_terms,
    _azimuth_terms as _azimuth_terms,
    calc_inclination as calc_inclination,
    calc_azimuth as calc_azimuth,
    mean_inclination_azimuth as mean_inclination_azimuth,
)


def debug_plot(polygons):
    import matplotlib.pyplot as plt
    _fig, ax = plt.subplots()
    pp = geo_utils.PolygonPlotter(ax)
    for i, polygon in enumerate(polygons, 1):
        pp.add(polygon, alpha=i * .1)
    pp.set_lim()
    plt.show()
