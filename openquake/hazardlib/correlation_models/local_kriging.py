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
"""Local-kriging extension of grid simulation to off-grid sites.

The implementation follows the local-kriging method recommended by Bailey
et al. (2022). It extends a simulated regular-grid field to station locations
in the following steps:

1. Map the stations to fractional grid coordinates. A station that coincides
   with a grid cell takes that cell's simulated value exactly.
2. Group the remaining stations by the grid box containing them and select a
   ``(2 * order)`` square neighborhood around each box.
3. For every group, construct the grid covariance ``C_GG``, station-to-grid
   covariance ``C_SG``, and station covariance ``C_SS``. The conditional
   distribution has mean ``C_SG C_GG^+ G`` and covariance
   ``C_SS - C_SG C_GG^+ C_GS``.
4. Apply the conditional mean to each simulated grid field and add an
   independent Gaussian draw from the conditional covariance.

For a spatial-cross-IMT model, these matrices include every IMT. Stations in
the same grid box are therefore sampled jointly across sites and IMTs.
For irregular targets we also group close neighbours across box boundaries.
Conditional errors belonging to different groups are treated as independent.
This is the approximation that makes the operation scalable.

Bailey, M. D., Bandyopadhyay, S., and Nychka, D. (2022). Adapting conditional
simulation using circulant embedding for irregularly spaced spatial data.
Stat, 11(1), e446. https://doi.org/10.1002/sta4.446
"""

from dataclasses import dataclass

import numpy
from scipy.spatial import cKDTree

from openquake.hazardlib.correlation_models.circulant_embedding import (
    CirculantEmbeddingFactor, EmbeddingError, FLOAT64_BYTES, GRID_TOLERANCE,
    RegularGridLayout)


DEFAULT_ORDER = 4
# Distances on the internal lattice are in grid cells.
INTERNAL_GRID_TOLERANCE = 1E-9
NEIGHBOUR_RADIUS = 0.5
MAX_GROUP_SIZE = 32

# Allow for group metadata per site and dense work arrays during inversion.
SITE_OVERHEAD_BYTES = 1024
CACHE_ENTRY_OVERHEAD_BYTES = 512
INVERSE_WORK_ARRAYS = 6
INDEX_BYTES = numpy.dtype(numpy.int64).itemsize


def _distances(first, second):
    """Return Euclidean distances between two projected point arrays."""
    differences = first[:, numpy.newaxis] - second[numpy.newaxis, :]
    return numpy.linalg.norm(differences, axis=-1)


def _grid_points(layout, indices):
    """Return selected grid-cell coordinates in kilometres."""
    rows, columns = numpy.divmod(indices, layout.grid_shape[1])
    return numpy.column_stack(
        (rows * layout.spacing[0], columns * layout.spacing[1]))


def covariance_root(covariance):
    """Return a real square root of a positive-semidefinite covariance."""
    covariance = (covariance + covariance.T) / 2
    eigenvalues, eigenvectors = numpy.linalg.eigh(covariance)
    scale = max(1.0, float(numpy.abs(eigenvalues).max()))
    tolerance = len(covariance) * numpy.finfo(float).eps * scale
    if eigenvalues.min() < -tolerance:
        raise ValueError(
            'The local conditional covariance is not positive semidefinite')
    return eigenvectors * numpy.sqrt(eigenvalues.clip(min=0))


def _neighborhood(box, order, shape):
    """Return flattened cells in a ``(2 * order)`` square neighborhood."""
    row, column = box
    rows = numpy.arange(row - order + 1, row + order + 1)
    columns = numpy.arange(column - order + 1, column + order + 1)
    if (rows.min() < 0 or columns.min() < 0 or
            rows.max() >= shape[0] or columns.max() >= shape[1]):
        raise EmbeddingError(
            'The correlation grid does not contain the local-kriging '
            'neighborhood; expand it around the stations first')
    rr, cc = numpy.meshgrid(rows, columns, indexing='ij')
    return (rr * shape[1] + cc).reshape(-1)


def _groups(points, off_grid, joint):
    # Keep local systems bounded even for dense clusters. Nearby sites
    # across a cell edge must share conditional errors as well as the grid.
    boxes = {}
    for i in off_grid:
        box = tuple(numpy.floor(points[i]).astype(int))
        boxes.setdefault(box, []).append(i)
    if not joint or not boxes:
        yield from sorted(boxes.items())
        return
    tree = cKDTree(points[off_grid])
    nearest = tree.query(
        points[off_grid], k=2, distance_upper_bound=NEIGHBOUR_RADIUS)[0]
    close = set(off_grid[nearest[:, 1] < NEIGHBOUR_RADIUS])
    used = set()
    for box, indices in sorted(boxes.items()):
        for i in indices:
            if i in used:
                continue
            neighbours = ()
            if i in close:
                _, near = tree.query(
                    points[i], k=MAX_GROUP_SIZE,
                    distance_upper_bound=NEIGHBOUR_RADIUS)
                neighbours = off_grid[near[near < len(off_grid)]]
            group = [i]
            used.add(i)
            for j in (*neighbours, *indices):
                if j not in used:
                    group.append(j)
                    used.add(j)
                    if len(group) == MAX_GROUP_SIZE:
                        break
            yield box, group


@dataclass(frozen=True)
class LocalKrigingGroup:
    """Conditional sampler for stations occupying one grid box."""

    station_indices: numpy.ndarray
    grid_indices: numpy.ndarray
    weights: numpy.ndarray
    conditional_root: numpy.ndarray
    error_slice: slice


def _build_group(model, imts, layout, station_points, station_indices,
                 box, order, grid_inverse, component, context, error_start):
    """Build one same-grid-box multivariate conditional distribution."""
    grid_indices = _neighborhood(box, order, layout.grid_shape)
    grid_points = _grid_points(layout, grid_indices)
    selected_stations = station_points[station_indices]
    cross_covariance = model.correlation_block(
        _distances(selected_stations, grid_points), imts, imts,
        component, context)
    station_covariance = model.correlation_block(
        _distances(selected_stations, selected_stations), imts,
        component=component, context=context)
    weights = cross_covariance @ grid_inverse
    conditional = station_covariance - weights @ cross_covariance.T
    try:
        root = covariance_root(conditional)
    except ValueError as exc:
        raise EmbeddingError(str(exc)) from exc
    error_stop = error_start + len(conditional)
    return LocalKrigingGroup(
        station_indices, grid_indices, weights, root,
        slice(error_start, error_stop))


class KrigingCache:
    """Bounded weights for one model, IMT sequence and fixed lattice."""

    def __init__(self, budget):
        self.remaining = budget
        self.weights = {}
        self.inverse = None

    def remember(self, key, group):
        """Store only translation-invariant arrays, never sampled fields."""
        size = (group.weights.nbytes + group.conditional_root.nbytes +
                len(key) + CACHE_ENTRY_OVERHEAD_BYTES)
        if size <= self.remaining:
            self.weights[key] = group.weights, group.conditional_root
            self.remaining -= size


def _local_groups(model, imts, layout, points, boxes, order,
                  component, context, cache, sids):
    # A translated window changes grid indices, but the weights of an
    # ordered group of sites are the same in every window on this lattice.
    groups = []
    error_start = 0
    inverse = cache.inverse if cache is not None else None
    offsets = None
    for box, indices in boxes:
        selected = numpy.asarray(indices, dtype=numpy.int64)
        if offsets is None:
            width = layout.grid_shape[1]
            axis = numpy.arange(1 - order, order + 1)
            offsets = (axis[:, None] * width + axis).ravel()
        if cache is not None:
            key = sids[selected].tobytes()
            cached = cache.weights.get(key)
            if cached is not None:
                weights, root = cached
                cells = offsets + (box[0] * width + box[1])
                end = error_start + len(root)
                groups.append(LocalKrigingGroup(
                    selected, cells, weights, root, slice(error_start, end)))
                error_start = end
                continue
        if inverse is None:
            cells = _neighborhood(box, order, layout.grid_shape)
            grid_points = _grid_points(layout, cells)
            covariance = model.correlation_block(
                _distances(grid_points, grid_points), imts,
                component=component, context=context)
            inverse = numpy.linalg.pinv(covariance, hermitian=True)
            if cache is not None and inverse.nbytes <= cache.remaining:
                cache.inverse = inverse
                cache.remaining -= inverse.nbytes
        group = _build_group(
            model, imts, layout, points, selected, box, order,
            inverse, component, context, error_start)
        if cache is not None:
            cache.remember(key, group)
        groups.append(group)
        error_start = group.error_slice.stop
    return tuple(groups), error_start


@dataclass(frozen=True)
class LocalKrigingFactor:
    """Map regular-grid fields and local errors to station fields."""

    layout: RegularGridLayout
    num_imts: int
    num_stations: int
    on_grid_stations: numpy.ndarray
    on_grid_cells: numpy.ndarray
    groups: tuple
    error_size: int

    @property
    def nbytes(self):
        """Return bytes retained by the station mapping and factors."""
        size = self.on_grid_stations.nbytes + self.on_grid_cells.nbytes
        for group in self.groups:
            size += group.station_indices.nbytes
            size += group.grid_indices.nbytes
            size += group.weights.nbytes
            size += group.conditional_root.nbytes
        return size

    @classmethod
    def build(cls, model, imts, layout, stations, order=DEFAULT_ORDER,
              component=None, context=None):
        """Build fourth-order local conditionals by default."""
        if not isinstance(layout, RegularGridLayout):
            raise TypeError('layout must be a RegularGridLayout')
        if not isinstance(order, (int, numpy.integer)) or order < 1:
            raise ValueError('order must be a positive integer')
        if not imts:
            raise ValueError('At least one IMT is required')

        points = numpy.column_stack(layout.grid_coordinates(stations))
        return cls.from_points(
            model, imts, layout, points, order, component, context,
            joint=False)

    @classmethod
    def from_points(cls, model, imts, layout, points, order=DEFAULT_ORDER,
                    component=None, context=None, joint=True,
                    memory_budget=None, cache=None, sids=None):
        """Build conditionals from fractional row and column coordinates."""
        rows, columns = points.T
        # A rounded station on a supplied grid can be snapped to the grid.
        # On an internal lattice preserve distinct locations and the nugget.
        tolerance = INTERNAL_GRID_TOLERANCE if joint else GRID_TOLERANCE
        rounded_rows = numpy.rint(rows)
        rounded_columns = numpy.rint(columns)
        on_grid = (
            (numpy.abs(rows - rounded_rows) <= tolerance) &
            (numpy.abs(columns - rounded_columns) <= tolerance))
        on_grid_stations = numpy.flatnonzero(on_grid)
        on_grid_rows = rounded_rows[on_grid].astype(int)
        on_grid_columns = rounded_columns[on_grid].astype(int)
        if (numpy.any(on_grid_rows < 0) or
                numpy.any(on_grid_rows >= layout.grid_shape[0]) or
                numpy.any(on_grid_columns < 0) or
                numpy.any(on_grid_columns >= layout.grid_shape[1])):
            raise ValueError('An on-grid station lies outside the grid')
        on_grid_cells = (
            on_grid_rows * layout.grid_shape[1] + on_grid_columns)

        station_points = numpy.column_stack(
            (rows * layout.spacing[0], columns * layout.spacing[1]))
        off_grid = numpy.flatnonzero(~on_grid)
        if memory_budget is not None:
            cells = (2 * order) ** 2
            m = len(imts)
            # Each site has grid weights and one row per IMT in its
            # group's conditional root. All groups share one grid inverse.
            per_site = (FLOAT64_BYTES * m ** 2 * (cells + MAX_GROUP_SIZE) +
                        INDEX_BYTES * cells + SITE_OVERHEAD_BYTES)
            matrix_bytes = FLOAT64_BYTES * (m * cells) ** 2
            required = (len(off_grid) * per_site +
                        INVERSE_WORK_ARRAYS * matrix_bytes)
            if required > memory_budget:
                raise EmbeddingError(
                    f'Local kriging requires about {required} bytes, '
                    'exceeding the correlation budget')
        boxes = _groups(points, off_grid, joint)
        groups, error_size = _local_groups(
            model, imts, layout, station_points, boxes, order,
            component, context, cache, sids)
        return cls(
            layout, len(imts), len(rows), on_grid_stations,
            on_grid_cells, groups, error_size)

    def apply(self, grid_fields, errors):
        """Return IMT-major station fields for one or more realizations."""
        grid_fields = numpy.asarray(grid_fields)
        errors = numpy.asarray(errors)
        grid_size = numpy.prod(self.layout.grid_shape)
        if (grid_fields.ndim != 3 or
                grid_fields.shape[:2] != (self.num_imts, grid_size)):
            raise ValueError(
                'Expected grid fields with shape '
                f'({self.num_imts}, {grid_size}, E)')
        num_events = grid_fields.shape[2]
        if errors.shape != (self.error_size, num_events):
            raise ValueError(
                f'Expected local errors with shape '
                f'({self.error_size}, {num_events})')

        result = numpy.empty(
            (self.num_imts, self.num_stations, num_events),
            dtype=numpy.result_type(grid_fields, errors))
        result[:, self.on_grid_stations] = grid_fields[
            :, self.on_grid_cells]
        for group in self.groups:
            local_grid = grid_fields[:, group.grid_indices].reshape(
                -1, num_events)
            local_errors = errors[group.error_slice]
            values = (group.weights @ local_grid +
                      group.conditional_root @ local_errors)
            result[:, group.station_indices] = values.reshape(
                self.num_imts, len(group.station_indices), num_events)
        return result


@dataclass(frozen=True)
class IrregularGridFactor:
    """Compose a CE field and conditional errors in a single random draw."""

    grid: CirculantEmbeddingFactor
    local: LocalKrigingFactor

    @property
    def input_size(self):
        return self.grid.input_size + self.local.error_size

    @property
    def output_size(self):
        return self.local.num_imts * self.local.num_stations

    def batch_size(self, memory_budget):
        """Account for fixed weights, grid samples and off-grid results."""
        fixed = (self.local.nbytes + self.grid.spectral_root.nbytes +
                 self.grid.site_indices.nbytes)
        extra = FLOAT64_BYTES * (self.local.error_size + self.output_size)
        per_field = self.grid.workspace_bytes_per_realization + extra
        if fixed + per_field > memory_budget:
            raise EmbeddingError(
                'Insufficient memory for one irregular field')
        return (memory_budget - fixed) // per_field

    def apply(self, samples):
        """Return IMT-major residuals at the requested sites."""
        n = self.grid.input_size
        grid = self.grid.apply(samples[:n]).reshape(
            self.local.num_imts, -1, samples.shape[1])
        values = self.local.apply(grid, samples[n:])
        return values.reshape(self.output_size, samples.shape[1])
