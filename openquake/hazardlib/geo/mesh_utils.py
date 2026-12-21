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

"""Numerical helpers for mesh geometry."""

import warnings

import numpy
import shapely.geometry
import shapely.ops
from scipy.spatial.distance import cdist

from openquake.baselib.general import gen_slices
from openquake.hazardlib.geo import geodetic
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


def min_cartesian_distances(source_xyz, target_xyz):
    """Return the minimum Cartesian distance for each target point."""
    # Slice targets to bound the size of each pairwise distance matrix.
    distances = []
    for slc in gen_slices(0, len(target_xyz), 10_000):
        distances.append(cdist(source_xyz, target_xyz[slc]).min(axis=0))
    return numpy.concatenate(distances)


def closest_point_indices(source_xyz, target_xyz):
    """Return the index of the closest source point for each target point."""
    return cdist(source_xyz, target_xyz).argmin(axis=0)


def geodetic_distance_matrix(lons, lats):
    """Return pairwise geodetic distances for one-dimensional coordinates."""
    return geodetic.geodetic_distance(lons[:, None], lats[:, None], lons, lats)


def joyner_boore_prefilter(source_coords, target_coords):
    """Return geodetic distances and indices needing planar refinement."""
    # we perform a hybrid calculation (geodetic mesh-to-mesh distance
    # and distance on the projection plane for close points). first,
    # we find the closest geodetic distance for each point of target
    # mesh to this one. in general that distance is greater than
    # the exact distance to enclosing polygon of this mesh and it
    # depends on mesh spacing. but the difference can be neglected
    # if calculated geodetic distance is over some threshold.
    distances = geodetic.min_geodetic_distance(
        source_coords, target_coords)
    # here we find the points for which calculated mesh-to-mesh
    # distance is below a threshold. this threshold is arbitrary:
    # lower values increase the maximum possible error, higher
    # values reduce the efficiency of that filtering. the maximum
    # error is equal to the maximum difference between a distance
    # from site to two adjacent points of the mesh and distance
    # from site to the line connecting them. thus the error is
    # a function of distance threshold and mesh spacing. the error
    # is maximum when the site lies on a perpendicular to the line
    # connecting points of the mesh and that passes the middle
    # point between them. the error then can be calculated as
    # ``err = trsh - d = trsh - \sqrt(trsh^2 - (ms/2)^2)``, where
    # ``trsh`` and ``d`` are distance to mesh points (the one
    # we found on the previous step) and distance to the line
    # connecting them (the actual distance) and ``ms`` is mesh
    # spacing. the threshold of 40 km gives maximum error of 314
    # meters for meshes with spacing of 10 km and 5.36 km for
    # meshes with spacing of 40 km. if mesh spacing is over
    # ``(trsh / \sqrt(2)) * 2`` then points lying in the middle
    # of mesh cells (that is inside the polygon) will be filtered
    # out by the threshold and have positive distance instead of 0.
    # so for threshold of 40 km mesh spacing should not be more
    # than 56 km (typical values are 5 to 10 km).
    idxs = (distances < 40).nonzero()[0]  # indices on the first dimension
    return distances, idxs


# Joyner-Boore distances of the points (xx, yy) from a 2D mesh of projected
# points `grid` of shape (R, C, 2); the distance is zero for the points
# inside a cell of the mesh (split in two triangles) and otherwise it is
# the distance from the closest edge of the cells, reduced by the tolerance,
# consistently with the buffered polygon of _get_proj_enclosing_polygon
def _rect_jb_distances(grid, xx, yy, tol):
    pts = numpy.stack([xx, yy], axis=-1)[:, None]  # shape (N, 1, 2)
    p00, p01 = grid[:-1, :-1].reshape(-1, 2), grid[:-1, 1:].reshape(-1, 2)
    p11, p10 = grid[1:, 1:].reshape(-1, 2), grid[1:, :-1].reshape(-1, 2)
    triangles = [(p00, p01, p11), (p00, p11, p10)]
    areas = numpy.array([_cross(v1 - v0, v2 - v0) for v0, v1, v2 in triangles])
    if (areas > 1E-12).all() or (areas < -1E-12).all():
        # all the cells have the same orientation, so the projected mesh
        # is not folded and the closest point of the projection to an
        # outside point is on the perimeter of the mesh
        a = numpy.concatenate([grid[0, :-1], grid[-1, :-1],
                               grid[:-1, 0], grid[:-1, -1]])
        b = numpy.concatenate([grid[0, 1:], grid[-1, 1:],
                               grid[1:, 0], grid[1:, -1]])
    else:  # degenerate or folded mesh, consider all the edges
        a = numpy.concatenate([grid[:, :-1].reshape(-1, 2),
                               grid[:-1, :].reshape(-1, 2)])
        b = numpy.concatenate([grid[:, 1:].reshape(-1, 2),
                               grid[1:, :].reshape(-1, 2)])
    ab = b - a
    ab2 = (ab * ab).sum(axis=-1)
    ap = pts - a  # shape (N, E, 2)
    t = numpy.clip((ap * ab).sum(axis=-1) / numpy.where(ab2, ab2, 1), 0, 1)
    dist = numpy.linalg.norm(ap - t[..., None] * ab, axis=-1).min(axis=1)

    # only the points in the bounding box of the mesh can be inside a cell
    lo, hi = grid.reshape(-1, 2).min(axis=0), grid.reshape(-1, 2).max(axis=0)
    inbox = ((pts[:, 0] >= lo) & (pts[:, 0] <= hi)).all(axis=1)
    if not inbox.any():
        return numpy.maximum(dist - tol, 0)
    pts = pts[inbox]
    inside = numpy.zeros(len(pts), bool)
    for (v0, v1, v2), area in zip(triangles, areas):
        # discard the degenerate triangles, to avoid false positives
        # with the points aligned with them
        ok = numpy.abs(area) > 1E-12
        v0, v1, v2 = v0[ok], v1[ok], v2[ok]
        c0 = _cross(v1 - v0, pts - v0)
        c1 = _cross(v2 - v1, pts - v1)
        c2 = _cross(v0 - v2, pts - v2)
        inside |= (((c0 >= 0) & (c1 >= 0) & (c2 >= 0)) |
                   ((c0 <= 0) & (c1 <= 0) & (c2 <= 0))).any(axis=1)
    dist[numpy.where(inbox)[0][inside]] = 0
    return numpy.maximum(dist - tol, 0)


# z-component of the cross product of 2D vectors
def _cross(u, v):
    return u[..., 0] * v[..., 1] - u[..., 1] * v[..., 0]


def triangulate(lons, lats, depths):
    """Return Cartesian mesh points and the three triangle edge arrays."""
    points = geo_utils.spherical_to_cartesian(lons, lats, depths)
    # triangulate the mesh by defining vectors of triangles edges:
    # →
    along_azimuth = points[:, 1:] - points[:, :-1]
    # ↑
    updip = points[:-1] - points[1:]
    # ↗
    diag = points[:-1, 1:] - points[1:, :-1]

    return points, along_azimuth, updip, diag


def cell_dimensions(points, along_azimuth, updip, diag):
    """Calculate each mesh cell’s centroid, length, width, and area."""
    top = along_azimuth[:-1]
    left = updip[:, :-1]
    tl_area = geo_utils.triangle_area(top, left, diag)
    top_length = numpy.sqrt(numpy.sum(top * top, axis=-1))
    left_length = numpy.sqrt(numpy.sum(left * left, axis=-1))

    bottom = along_azimuth[1:]
    right = updip[:, 1:]
    br_area = geo_utils.triangle_area(bottom, right, diag)
    bottom_length = numpy.sqrt(numpy.sum(bottom * bottom, axis=-1))
    right_length = numpy.sqrt(numpy.sum(right * right, axis=-1))

    cell_area = tl_area + br_area

    tl_center = (points[:-1, :-1] + points[:-1, 1:] + points[1:, :-1]) / 3
    br_center = (points[:-1, 1:] + points[1:, :-1] + points[1:, 1:]) / 3

    cell_center = ((tl_center * tl_area.reshape(tl_area.shape + (1, ))
                    + br_center * br_area.reshape(br_area.shape + (1, )))
                   / cell_area.reshape(cell_area.shape + (1, )))

    cell_length = ((top_length * tl_area + bottom_length * br_area)
                   / cell_area)
    cell_width = ((left_length * tl_area + right_length * br_area)
                  / cell_area)

    return cell_center, cell_length, cell_width, cell_area


def projected_convex_hull(lons, lats):
    """Return the projection and convex hull of mesh coordinates."""
    # create a projection centered in the center of points collection
    proj = geo_utils.OrthographicProjection.from_(
        lons.flatten(), lats.flatten())

    # project all the points and create a shapely multipoint object.
    # need to copy an array because otherwise shapely misinterprets it
    coords = proj(lons.flatten(), lats.flatten()).T
    multipoint = shapely.geometry.MultiPoint(coords)
    # create a 2d polygon from a convex hull around that multipoint
    return proj, multipoint.convex_hull


def projected_enclosing_polygon(lons, lats, tolerance):
    """Return the projection and buffered outline of mesh stripes."""
    if len(lons.shape) == 1:  # 1D mesh
        lons = lons.reshape(len(lons), 1)
        lats = lats.reshape(len(lats), 1)
    else:  # 2D mesh
        lons = lons.T
        lats = lats.T
    proj = geo_utils.OrthographicProjection.from_(lons, lats)
    mesh2d = proj(lons, lats).T
    lines = iter(mesh2d)
    # we iterate over horizontal stripes, keeping the "previous"
    # line of points. we keep it reversed, such that together
    # with the current line they define the sequence of points
    # around the stripe.
    prev_line = next(lines)[::-1]
    polygons = []
    for i, line in enumerate(lines):
        coords = numpy.concatenate((prev_line, line, prev_line[0:1]))
        # create the shapely polygon object from the stripe
        # coordinates and simplify it (remove redundant points,
        # if there are any lying on the straight line).
        stripe = shapely.geometry.LineString(coords).simplify(
            tolerance)
        # ignore RuntimeWarning: divide by zero in .buffer
        # since it is raised by shapely and there is nothing we can do
        # see https://github.com/gem/oq-engine/issues/10009
        with warnings.catch_warnings():
            warnings.filterwarnings('ignore', category=RuntimeWarning)
            stripe = stripe.buffer(tolerance, 2)
        polygons.append(shapely.geometry.Polygon(stripe.exterior))
        prev_line = line[::-1]

    # ignore RuntimeWarning: divide by zero encountered in unary_union
    # since it is raised by shapely and there is nothing we can do
    # see https://github.com/gem/oq-engine/issues/10009
    with warnings.catch_warnings():
        warnings.filterwarnings('ignore', category=RuntimeWarning)
        polygon = shapely.ops.unary_union(polygons).simplify(
            tolerance)
    # debug_plot(polygons)
    return proj, polygon
