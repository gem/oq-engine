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

"""Numerical helpers for mesh reduction and orientation."""

import numpy

from openquake.hazardlib.geo import utils as geo_utils


def reduce1d(array, n):
    """
    Reduce a 1-dimensional array by `n` times (approximately). For instance

    >>> arr = numpy.arange(0, 1, .1)
    >>> reduce1d(arr, 2)
    array([0. , 0.1, 0.3, 0.5, 0.7, 0.9])
    >>> reduce1d(arr, 5)
    array([0. , 0.1, 0.6, 0.9])
    >>> reduce1d(arr, 9)
    array([0. , 0.1, 0.9])
    """
    size, = array.shape
    if size <= 3:
        return array
    reduced = array[1:-1:n]
    res = numpy.empty(len(reduced) + 2, array.dtype)
    res[0] = array[0]
    res[1:-1] = reduced
    res[-1] = array[-1]
    return res


def reduce2d(array, n):
    """
    Reduce a 2-dimensional array by `n^2` times (approximately). For instance

    >>> arr = numpy.array([numpy.arange(0, 1, .1) for _ in range(5)])
    >>> arr.shape
    (5, 10)
    >>> reduce2d(arr, 5)
    array([[0. , 0.1, 0.6, 0.9],
           [0. , 0.1, 0.6, 0.9],
           [0. , 0.1, 0.6, 0.9]])
    """
    size0, _ = array.shape
    rows = []
    idxs = numpy.arange(size0, dtype=int)
    for idx in reduce1d(idxs, n):
        rows.append(reduce1d(array[idx], n))
    return numpy.array(rows)


def sqrt(array):
    # due to numerical errors an array of positive values can become negative;
    # for instance: 1 - array([[ 0.99999989,  1.00000001,  1.        ]]) =
    # array([[  1.08272703e-07,  -5.19256105e-09,  -3.94126065e-10]])
    # here we replace the small negative values with zeros
    array[array < 0] = 0
    return numpy.sqrt(array)


def _weighted_angle_terms(cosine, area, sign=1):
    # Derive the sine magnitude from cosine; azimuth supplies its sign.
    # The area-weighted vector components can then be summed for the mean.
    return area * cosine, area * sqrt(1 - cosine * cosine) * sign


def _azimuth_terms(along, west, north, area):
    # A negative west projection means the edge points west, so its azimuth
    # is negative. Treat zero as positive for edges pointing north or south.
    sign = numpy.sign(numpy.sign(numpy.sum(along * west, axis=-1)) + 0.1)
    # The north projection gives the azimuth cosine. Like inclination, the
    # weighted mean is computed from the sum of circular vector components.
    cosine = numpy.sum(along * north, axis=-1)
    return _weighted_angle_terms(cosine, area, sign)


def calc_inclination(earth_surface_tangent_normal, tl_normal, tl_area,
                     br_normal, br_area):
    # inclination calculation
    # top-left triangles
    en = earth_surface_tangent_normal[:-1, :-1]
    # cosine of inclination of the triangle is scalar product
    # of vector normal to triangle plane and (normalized) vector
    # pointing to top left corner of a triangle from earth center
    incl_cos = numpy.sum(en * tl_normal, axis=-1).clip(-1.0, 1.0)
    # we calculate average angle using mean of circular quantities
    # formula: define 2d vector for each triangle where length
    # of the vector corresponds to triangle's weight (we use triangle
    # area) and angle is equal to inclination angle. then we calculate
    # the angle of vector sum of all those vectors and that angle
    # is the weighted average; here we return the 2d vectors of each
    # cell, so that the sum can be performed on any set of cells
    xi, yi = _weighted_angle_terms(incl_cos, tl_area)

    # bottom-right triangles
    en = earth_surface_tangent_normal[1:, 1:]
    # we need to clip scalar product values because in some cases
    # they might exceed range where arccos is defined ([-1, 1])
    # because of floating point imprecision
    incl_cos = numpy.sum(en * br_normal, axis=-1).clip(-1.0, 1.0)
    # weighted angle vectors are calculated independently for top-left
    # and bottom-right triangles of each cell in a mesh. here we
    # combine both, see mean_inclination_azimuth for the weighted mean
    xbr, ybr = _weighted_angle_terms(incl_cos, br_area)
    return xi + xbr, yi + ybr


def calc_azimuth(points, along_azimuth, tl_area, br_area):
    # azimuth calculation is done similar to one for inclination. we also
    # do separate calculations for top-left and bottom-right triangles
    # and also combine results using mean of circular quantities approach

    # unit vector along z axis
    z_unit = numpy.array([0.0, 0.0, 1.0])

    # unit vectors pointing west from each point of the mesh, they define
    # planes that contain meridian of respective point
    norms_west = geo_utils.normalized(numpy.cross(points + z_unit, points))
    # unit vectors parallel to planes defined by previous ones. they are
    # directed from each point to a point lying on z axis on the same
    # distance from earth center
    norms_north = geo_utils.normalized(numpy.cross(points, norms_west))
    # need to normalize triangles' azimuthal edges because we will project
    # them on other normals and thus calculate an angle in between
    along_azimuth = geo_utils.normalized(along_azimuth)

    # Calculate terms for the top-left triangles.
    xa, ya = _azimuth_terms(along_azimuth[:-1], norms_west[:-1, :-1],
                            norms_north[:-1, :-1], tl_area)
    # For azimuth's [0, 360) range, west sets the sine's sign.
    # Calculate the bottom-right triangles and combine both cell halves.
    xbr, ybr = _azimuth_terms(along_azimuth[1:], norms_west[1:, 1:],
                              norms_north[1:, 1:], br_area)
    return xa + xbr, ya + ybr


def mean_inclination_azimuth(xi, yi, xa, ya, on_surface):
    """
    :param xi, yi: summed area-weighted cosine and sine of the inclination
    :param xa, ya: summed area-weighted cosine and sine of the azimuth
    :param on_surface: True if the mesh is on the earth surface
    :returns: the mean inclination in [0, 90] and azimuth in [0, 360)
    """
    # on the earth surface the inclination is zero
    inclination = 0 if on_surface else numpy.degrees(numpy.arctan2(yi, xi))
    azimuth = numpy.degrees(numpy.arctan2(ya, xa))
    if inclination > 90:
        # average inclination is over 90 degree, that means that we need
        # to reverse azimuthal direction in order for inclination to be
        # in range [0, 90]
        inclination = 180 - inclination
        azimuth += 180
    return inclination, azimuth % 360
