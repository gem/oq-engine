# The Hazard Library
# Copyright (C) 2026 GEM Foundation
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program. If not, see <http://www.gnu.org/licenses/>.

from types import SimpleNamespace

import numpy
import pytest
from pyproj import Transformer

from openquake.hazardlib.correlation_models.base import ResidualComponent
from openquake.hazardlib.correlation_models.circulant_embedding import (
    CirculantEmbeddingFactor, RegularGridLayout)
from openquake.hazardlib.correlation_models.local_kriging import (
    IrregularGridFactor, KrigingCache, LocalKrigingFactor)
from openquake.hazardlib.correlation_models.spatial_cross_imt.du_ning_2021 \
    import DuNing2021
from openquake.hazardlib.imt import PGA, SA


IMTS = [PGA(), SA(0.3)]


EPS = 1E-10

TEST_CRS = '+proj=tmerc +lon_0=-123 +k=1 +datum=WGS84 +units=m +no_defs'


def geographic_sites(x, y):
    """Return geographic sites for projected coordinates in TEST_CRS."""
    transformer = Transformer.from_crs(TEST_CRS, 4326, always_xy=True)
    x = numpy.asarray(x, dtype=float)
    y = numpy.asarray(y, dtype=float)
    if len(x) == 1:
        lon, lat = transformer.transform(float(x[0]), float(y[0]))
        lons, lats = numpy.array([lon]), numpy.array([lat])
    else:
        lons, lats = transformer.transform(x, y)
    return SimpleNamespace(lons=numpy.asarray(lons), lats=numpy.asarray(lats))


def grid_sites(shape):
    rows, columns = numpy.indices(shape)
    return geographic_sites(
        500_000 + columns.ravel() * 1_000,
        4_200_000 + rows.ravel() * 1_000)


def projected_points(sites, crs):
    transformer = Transformer.from_crs(4326, crs, always_xy=True)
    x, y = transformer.transform(sites.lons, sites.lats)
    return numpy.column_stack((numpy.asarray(y), numpy.asarray(x))) / 1_000


def distances(first, second):
    differences = first[:, numpy.newaxis] - second[numpy.newaxis, :]
    return numpy.linalg.norm(differences, axis=-1)


def test_exact_local_distribution():
    # An order-two neighborhood covers this complete 4 x 4 grid. Sampling
    # two stations in the same box is therefore identical to constructing
    # their full dense joint covariance with the grid.
    model = DuNing2021()
    grid = grid_sites((4, 4))
    stations = geographic_sites(
        [501_000, 501_300, 501_700],
        [4_201_000, 4_201_200, 4_201_800])
    layout = RegularGridLayout.from_sites(grid, crs=TEST_CRS)
    ce = CirculantEmbeddingFactor.build(
        model, IMTS, layout.grid_shape, layout.spacing,
        ResidualComponent.WITHIN_EVENT)
    local = LocalKrigingFactor.build(
        model, IMTS, layout, stations, order=2,
        component=ResidualComponent.WITHIN_EVENT)

    total_inputs = ce.input_size + local.error_size
    basis = numpy.eye(total_inputs)
    grid_fields = ce.apply(basis[:ce.input_size]).reshape(
        len(IMTS), -1, total_inputs)
    station_fields = local.apply(
        grid_fields, basis[ce.input_size:])
    applied = numpy.concatenate(
        (grid_fields.reshape(len(IMTS) * len(grid.lons), total_inputs),
         station_fields.reshape(
             len(IMTS) * len(stations.lons), total_inputs)))

    grid_points = projected_points(grid, TEST_CRS)
    station_points = projected_points(stations, TEST_CRS)
    all_points = numpy.concatenate((grid_points, station_points))
    full = model.correlation_block(
        distances(all_points, all_points), IMTS,
        component=ResidualComponent.WITHIN_EVENT)
    grid_count = len(grid.lons)
    indices = numpy.concatenate([
        numpy.arange(m * len(all_points), m * len(all_points) + grid_count)
        for m in range(len(IMTS))] + [
        numpy.arange(m * len(all_points) + grid_count,
                     (m + 1) * len(all_points))
        for m in range(len(IMTS))])
    expected = full[numpy.ix_(indices, indices)]
    numpy.testing.assert_allclose(
        applied @ applied.T, expected, atol=EPS)


def test_grid_padding_required():
    model = DuNing2021()
    grid = grid_sites((4, 4))
    edge_station = geographic_sites([500_300], [4_200_400])
    layout = RegularGridLayout.from_sites(grid, crs=TEST_CRS)

    with pytest.raises(ValueError, match='expand it'):
        LocalKrigingFactor.build(
            model, IMTS, layout, edge_station, order=2)

    expanded = layout.expanded(edge_station, margin=2)
    factor = LocalKrigingFactor.build(
        model, IMTS, expanded, edge_station, order=2)
    assert factor.error_size == len(IMTS)
    assert factor.groups[0].grid_indices.size == 16


def test_input_shapes():
    model = DuNing2021()
    grid = grid_sites((4, 4))
    stations = geographic_sites([501_300], [4_201_200])
    layout = RegularGridLayout.from_sites(grid, crs=TEST_CRS)
    factor = LocalKrigingFactor.build(
        model, IMTS, layout, stations, order=2)

    with pytest.raises(ValueError, match='Expected grid fields'):
        factor.apply(numpy.zeros((2, 15, 1)), numpy.zeros((2, 1)))
    with pytest.raises(ValueError, match='Expected local errors'):
        factor.apply(numpy.zeros((2, 16, 1)), numpy.zeros((1, 1)))


def test_irregular_joint_targets():
    # The first two sites straddle a cell boundary, 100 m apart.
    model = DuNing2021()
    xy = numpy.array([[.95, .5], [1.05, .5], [2.05, .5], [0., 0.]])
    sites = geographic_sites(
        500_000 + 1000 * xy[:, 0], 4_200_000 + 1000 * xy[:, 1])
    layout, points = RegularGridLayout.covering(sites, 2, crs=TEST_CRS)
    local = LocalKrigingFactor.from_points(
        model, IMTS, layout, points, order=2)
    ce = CirculantEmbeddingFactor.build(
        model, IMTS, layout.grid_shape, layout.spacing,
        min_embedding=layout.min_embedding)
    factor = IrregularGridFactor(ce, local)
    # Apply the small local mapping to the exact grid covariance. Avoid
    # constructing an identity matrix the size of the periodic embedding.
    n = ce.output_size
    basis = numpy.eye(n + local.error_size)
    mapping = local.apply(
        basis[:n].reshape(2, n // 2, -1), basis[n:]).reshape(
            factor.output_size, -1)
    grid = numpy.indices(layout.grid_shape).reshape(2, -1).T
    cov = model.correlation_block(distances(grid, grid), IMTS)
    basis[:n, :n] = cov
    actual = mapping @ basis @ mapping.T
    expected = model.correlation_block(distances(xy, xy), IMTS)
    numpy.testing.assert_allclose(actual, expected, atol=.02)
    numpy.testing.assert_allclose(actual.diagonal(), 1., atol=EPS)
    numpy.testing.assert_allclose(actual[0, 1], expected[0, 1], atol=EPS)
    assert factor.apply(numpy.zeros((factor.input_size, 2))).shape == (8, 2)
    with pytest.raises(ValueError, match='budget'):
        CirculantEmbeddingFactor.build(
            model, IMTS, (100000, 100000), 1., memory_budget=1024)


def test_translated_windows():
    sites = geographic_sites(
        [500200, 501350, 502300], [4200300, 4201200, 4201600])
    layout, points = RegularGridLayout.covering(sites, 4, crs=TEST_CRS)
    cache = KrigingCache(2**20)
    model = DuNing2021()
    sids = numpy.arange(3)
    first = LocalKrigingFactor.from_points(
        model, IMTS, layout, points, cache=cache, sids=sids)
    smaller, xy = layout.window(points[1:], 4)
    cached = LocalKrigingFactor.from_points(
        model, IMTS, smaller, xy, cache=cache, sids=sids[1:])
    fresh = LocalKrigingFactor.from_points(model, IMTS, smaller, xy)
    assert cached.groups[0].weights is first.groups[1].weights
    for a, b in zip(cached.groups, fresh.groups):
        numpy.testing.assert_array_equal(a.grid_indices, b.grid_indices)
        numpy.testing.assert_allclose(a.weights, b.weights, atol=EPS)
