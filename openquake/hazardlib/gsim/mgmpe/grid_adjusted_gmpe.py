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

"""
Module :mod:`openquake.hazardlib.mgmpe.grid_adjusted_gmpe` implements
:class:`~openquake.hazardlib.mgmpe.GridAdjustedGMPE`
"""
import json
import os
import ctypes
import h5py
import h3
from h3.api import basic_int as h3_int
from h3._cy import latlng as h3_latlng
import numpy as np
from numba import types, typeof
from numba.typed import Dict

from openquake.hazardlib import const, imt as imt_module
from openquake.baselib.general import gen_slices
from openquake.baselib.performance import compile
from openquake.hazardlib.geo.geodetic import (
    npoints_between, geodetic_distance, spherical_to_cartesian)
from openquake.hazardlib.geo.utils import cartesian_to_spherical
from openquake.hazardlib.gsim.base import GMPE, registry


SUPPORTED_RAY_ORIGINS = frozenset({"epicentre", "closest_rupture"})


def load_sigma_for_term(grp, term, imt_str, location, sig_action,
                        cell_ids, grids, sig_scalars):
    """
    Load the sigma adjustment for one term/IMT group into
    grids[imt_str][term]["sig"] (per-cell) OR sig_scalars (scalar).
    """
    sig_key = f"{term}_sig"
    has_sig_attr = sig_key in grp.attrs
    has_sig_dataset = sig_key in grp
    if has_sig_attr and has_sig_dataset:
        # Raise an error if requesting both scalar and per-cell
        raise ValueError(
            f"Both scalar adjustment and per-cell dataset '{sig_key}' "
            f"found for term '{term}', IMT '{imt_str}'. Provide only one.")
    if not has_sig_attr and not has_sig_dataset:
        # Raise an error if not specifiy scalar or per cell
        # but requested a sigma adjustment
        raise ValueError(
            f"sig_adjustment '{sig_action}' requested for term '{term}' "
            f"but '{sig_key}' is missing for '{imt_str}'")
    if has_sig_dataset and location == "path":
        # Raise an error if requesting per-cell sigma
        # adjustment with a path-based term
        raise ValueError(
            f"Per-cell sigma is not currently supported for "
            f"path-based terms (term '{term}'). Use a "
            f"scalar adjustment instead.")
    sig_vals = grp[sig_key][:] if has_sig_dataset else grp.attrs[sig_key]
    if np.any(sig_vals < 0):
        raise ValueError(
            f"Negative _sig value found for term "
            f"'{term}' and IMT '{imt_str}'")
    if has_sig_dataset:
        grids[imt_str][term]["sig"] = dict(zip(cell_ids, sig_vals))
    else:
        sig_scalars[imt_str][term] = sig_vals


def build_raytrace_grid(cell_ids, mean_vals):
    """
    Build the H3 cell-id lookup for one path-based term/IMT.

    Returns {integer_cell_id: per_km_adj_value}, avoiding string conversion
    at each sample. Raytracing resolves each sample point to a stored cell
    with finest-to-coarsest fallback (see raytrace_path_adj).
    """
    return {h3.str_to_int(cell) if isinstance(cell, str) else cell: value
            for cell, value in zip(cell_ids, mean_vals)}


def _normalise_realization_index(realization_index):
    """
    Return None (central) or an int (branch). Rejects floats and bools so
    a typo in the gmmLT XML or a direct Python call raises instead of
    silently selecting the wrong column.
    """
    if realization_index == '' or realization_index is None:
        return None
    if isinstance(realization_index, bool) or not isinstance(
            realization_index, int):
        raise TypeError(
            f"realization_index must be int, got "
            f"{type(realization_index).__name__}: {realization_index!r}")
    return realization_index


def _check_double_count(realization_index, epsilons):
    """
    Reject the combination of a posterior realization with a non-zero
    per-term epsilon. The realization is already a sample from the
    posterior, so adding ``eps * mean_se`` on top of it counts the same
    uncertainty twice.
    """
    if realization_index is None:
        return
    nonzero = {t: e for t, e in (epsilons or {}).items() if e}
    if nonzero:
        raise ValueError(
            f"realization_index={realization_index} cannot be combined "
            f"with non-zero epsilons {nonzero}; use one or the other.")


def load_residual_grids(hdf5_path, realization_index=None):
    """
    Load the hdf5 residual grids into a dict with seven keys:

    * grids: nested dict of
      {imt_str: {term: {"mean":    {cell_id: float},
                        "sig":     {cell_id: float},
                        "mean_se": {cell_id: float}}, ...}}
      for hypo/site-based terms only. The "sig" key is present only when
      sig_adjustment is not "none" and the sigma is given as a per-cell
      dataset named "{term}_sig". The "mean_se" key is present only when
      the HDF5 includes a per-cell dataset "{term}_mean_se" (used by the
      epsilons kwarg of GridAdjustedGMPE). Per-cell sigma is not supported
      for path-based terms.

    * raytrace_grids: {term: {imt_str: {cell_id: val}, ...}} - H3 cell-id
      lookups for path-based terms (used in raytracing), stored per term
      per IMT (cell grids can differ across IMTs and across terms).

    * raytrace_se_grids: same structure as raytrace_grids but holding the
      per-cell SE on the mean for path-based terms. Populated only when
      the HDF5 includes a per-cell "{term}_mean_se" dataset.

    * raytrace_masks: {(term, imt_str): (lon_origin, lat_origin, mask)}
      - per h3
      resolution, the lat/lon boxes where the path points may hit a cell
      of raytrace_grids; used to skip the lookups which would miss. It
      starts empty and is filled for the terms/IMTs actually used.

    * sig_scalars: {imt_str: {term: float}} - one sigma adjustment scalar
      per term per IMT. Populated when sig_adjustment is not "none" and the
      sigma is given as a scalar adjustment (group attribute "{term}_sig").

      NOTE: sig_scalars and grids[imt][term]["sig"] are mutually exclusive
      for each term/IMT - the presence of both raises an error.

    * h3_res: sorted (coarsest to finest) list of h3 resolutions, derived
      automatically from the cell IDs in the grids.

    * res_terms: dict mapping each term name to a sub-dict with three keys:

      - location (required): how to resolve the correction spatially;
        one of "hypo", "site", or "path".

      - sig_adjustment (optional, default "none"): the action to apply
        to the GMM sigma component - "sub", "add", "replace", or "none".
        When not "none", a sigma value must be provided in the HDF5 for
        each IMT group as either a scalar group attribute "{term}_sig" or
        a per-cell dataset of the same name (see above). Per-cell sigma
        lookup is not supported currently for path-based terms.

      - sig_comp_modified (required when sig_adjustment is not "none"):
        which sigma component to modify - "tau", "phi", or "sig".

    :param hdf5_path:
        Path to the HDF5 containing the grid adjustments.
    :param realization_index:
        Select this column of every {term}_realizations dataset.
        None or an empty string uses the central mean.
    """
    return _load_grids(hdf5_path, _normalise_realization_index(
        realization_index), {})


# Read only the chosen column. All terms and IMTs must agree on draw count.
def _read_mean(grp, term, index, n_cells, n_draws):
    if index is None:
        return grp[term][:], n_draws
    key = f"{term}_realizations"
    context = f"{grp.file.filename} [{grp.name}] '{key}'"
    if key not in grp:
        raise ValueError(f"{context}: missing for realization_index={index}")
    stack = grp[key]
    if stack.ndim != 2:
        raise ValueError(f"{context}: must be 2D, got ndim={stack.ndim}")
    rows, draws = stack.shape
    if rows != n_cells:
        raise ValueError(f"{context}: {rows} rows but expected {n_cells}")
    if n_draws is not None and draws != n_draws:
        raise ValueError(f"{context}: stacks must share a single column count")
    if not 0 <= index < draws:
        raise ValueError(f"{context}: realization_index={index} out of range")
    values = stack[:, index]
    if not np.all(np.isfinite(values)):
        raise ValueError(f"{context}: non-finite values in column {index}")
    return values, draws


# Copy only the containers holding means. Read the other data on a cold load.
def _load_grids(hdf5_path, index, shared):
    grids = {}
    raytrace_grids = {}
    sig_scalars = shared.get("sig_scalars", {})
    raytrace_se_grids = shared.get("raytrace_se_grids", {})
    resolutions = set()
    n_draws = None
    with h5py.File(hdf5_path, "r") as hf:
        res_terms = (shared["res_terms"] if shared else
                     json.loads(hf.attrs["res_terms"]))
        if shared:
            path_ray_origin = shared["path_ray_origin"]
        else:
            path_ray_origin = hf.attrs.get("path_ray_origin", "epicentre")
            if isinstance(path_ray_origin, bytes):
                path_ray_origin = path_ray_origin.decode()
            if path_ray_origin not in SUPPORTED_RAY_ORIGINS:
                raise ValueError(
                    f"Invalid path_ray_origin {path_ray_origin!r} in "
                    f"{hdf5_path}")
        for term, cfg in res_terms.items():
            location = cfg["location"]
            sig_action = cfg.get("sig_adjustment", "none")
            for imt_str, grp in hf[term].items():
                entries = grids.setdefault(imt_str, {})
                cell_ids = grp["cell_id"][:].astype(str)
                mean, n_draws = _read_mean(
                    grp, term, index, len(cell_ids), n_draws)
                if location == "path":
                    raytrace_grids.setdefault(term, {})[imt_str] = (
                        build_raytrace_grid(cell_ids, mean))
                else:
                    entry = (shared["grids"][imt_str][term].copy()
                             if shared else {})
                    entry["mean"] = dict(zip(cell_ids, mean))
                    entries[term] = entry
                if shared:
                    continue

                resolutions.update(h3.get_resolution(c) for c in cell_ids)
                sig_scalars.setdefault(imt_str, {})
                if sig_action != "none":
                    load_sigma_for_term(
                        grp, term, imt_str, location, sig_action,
                        cell_ids, grids, sig_scalars)

                # Per-cell SE is used by epsilon branches.
                se_key = f"{term}_mean_se"
                if se_key not in grp:
                    continue
                se = grp[se_key][:]
                if not np.all(np.isfinite(se)) or np.any(se < 0):
                    raise ValueError(
                        f"Negative or non-finite '{se_key}' for "
                        f"term '{term}', IMT '{imt_str}'")
                if location == "path":
                    raytrace_se_grids.setdefault(term, {})[imt_str] = (
                        build_raytrace_grid(cell_ids, se))
                else:
                    entries[term]["mean_se"] = dict(zip(cell_ids, se))

    if not shared:
        shared = {"sig_scalars": sig_scalars,
                  "raytrace_se_grids": raytrace_se_grids, "raytrace_masks": {},
                  "h3_res": sorted(resolutions), "res_terms": res_terms,
                  "path_ray_origin": path_ray_origin}
    return dict(shared, grids=grids, raytrace_grids=raytrace_grids)


# File stat signature -> index -> grid data, shared across GSIM instances.
_GRID_CACHE = {}


def get_residual_grids(hdf5_path, realization_index=None):
    """Reuse loaded grids and share realization-independent data."""
    index = _normalise_realization_index(realization_index)
    path = os.path.abspath(hdf5_path)
    stat = os.stat(path)
    key = (path, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
    branches = _GRID_CACHE.setdefault(key, {})
    if index not in branches:
        shared = next(iter(branches.values()), {})
        branches[index] = _load_grids(path, index, shared)
    return branches[index]


def raytrace_path_adj(grid, hypo_lons, hypo_lats, site_lons, site_lats,
                      h3_res, origin_depths=None, site_depths=None):
    """
    For each origin-to-site path (travel path) apply an adjustment based
    on the distance traversed through each (h3) grid cell. A conventional
    example would be if the user had a grid with an attenuation rate per km
    within each grid cell. The function will compute the distance through
    that cell, and retrieve a correction proportional to this distance to
    mean ground-motion.

    :param grid:
        {cell_id: per_km_adj_value} for a single term and given imt
    :param hypo_lons:
        Array of origin longitudes (epicentre, or closest-rupture-point
        under the ``closest_rupture`` convention)
    :param hypo_lats:
        Array of origin latitudes
    :param site_lons:
        Array of site longitudes
    :param site_lats:
        Array of site latitudes
    :param h3_res:
        Sorted list of h3 resolution levels (coarse to fine) present
        in the stored grid; iterated finest-to-coarsest at lookup.
    :param origin_depths:
        Per-record origin depths (km); triggers the 3-D branch sampling
        along the straight Cartesian chord between site and origin, with
        cell-sum equal to that geometric chord length. ``None`` keeps
        the 2-D surface-arc path (cell-sum = great-circle distance).
    :param site_depths:
        Per-record site depths (km); defaults to zero. Only used with
        ``origin_depths``.
    :returns:
        adjustment_vals array of shape (len(hypo_lons),)
    """
    return _raytrace_path_adjs(
        {"mean": grid}, hypo_lons, hypo_lats, site_lons, site_lats,
        h3_res, origin_depths=origin_depths,
        site_depths=site_depths)["mean"]


# Number of points used to discretise each path
NPTS = 100
# Bound the temporary arrays used when discretising paths in batches.
PATH_BLOCKSIZE = 1000

# Margin in degrees around the vertices of a cell and step in degrees of
# the masks; for cells of resolution >= MASK_MIN_RES and latitudes within
# MASK_MAX_LAT the margin is larger than the bulge of the great-circle
# edges (under 0.07 degrees), otherwise the masks are not used
MASK_MARGIN = 0.1
MASK_STEP = 0.1
MASK_MIN_RES = 2
MASK_MAX_LAT = 80.
MAX_GRID_CELLS = 1 << 31


# For each h3 resolution, a lat/lon raster flagging the boxes which may
# contain points of a stored cell of that resolution, i.e. the boxes
# overlapping the bounding box of the cell vertices enlarged by the margin.
# Points in a box not flagged cannot be in a stored cell, so their h3
# lookups would miss and can be skipped; returns the mask origins and raster,
# with candidate_mask None if the margin is not guaranteed to be enough
def _build_masks(grid, h3_res):
    boxes = []  # (resolution index, lat1, lat2, lon1, lon2)
    for cell in grid:
        cell = h3.str_to_int(cell) if isinstance(cell, str) else cell
        res = h3_int.get_resolution(cell)
        if res not in h3_res:  # never looked up
            continue
        bound = np.array(h3_int.cell_to_boundary(cell))
        lats, lons = bound[:, 0], bound[:, 1]
        if res < MASK_MIN_RES or np.abs(lats).max() > MASK_MAX_LAT:
            return 0., 0., None
        if lons.max() - lons.min() > 180:  # across the antimeridian
            lons = np.array([-180., 180.])
        boxes.append((h3_res.index(res),
                      lats.min() - MASK_MARGIN, lats.max() + MASK_MARGIN,
                      lons.min() - MASK_MARGIN, lons.max() + MASK_MARGIN))
    if not boxes:
        return 0., 0., np.zeros((len(h3_res), 0, 0), bool)
    arr = np.array(boxes)
    lat_origin, lon_origin = arr[:, 1].min(), arr[:, 3].min()
    nlat = int(np.floor((arr[:, 2].max() - lat_origin) / MASK_STEP)) + 1
    nlon = int(np.floor((arr[:, 4].max() - lon_origin) / MASK_STEP)) + 1
    # With the current step, margin and latitude limit, at most about
    # 93 MB per term/IMT: 16 resolutions * 1603 * 3603 one-byte bools.
    # The rectangle includes empty areas between stored cells.
    candidate_mask = np.zeros((len(h3_res), nlat, nlon), bool)
    for r, lat1, lat2, lon1, lon2 in boxes:
        i1, i2 = np.floor(
            (np.array([lat1, lat2]) - lat_origin) / MASK_STEP)
        j1, j2 = np.floor(
            (np.array([lon1, lon2]) - lon_origin) / MASK_STEP)
        candidate_mask[int(r), int(i1):int(i2) + 1,
                       int(j1):int(j2) + 1] = True
    return lon_origin, lat_origin, candidate_mask


# The C symbol latLngToCell is linked statically in the h3 extensions and
# is exported only by ELF/Mach-O builds, not by the MSVC ones on Windows.
# The portable way is the Cython C API: the capsule exported by h3._cy.latlng
# points to the C implementation of the cpdef function latlng_to_cell
# (degrees, resolution, skip_dispatch flag), which returns 1 on error.
# Pass the callable to Numba as an argument, so the compiled cache does not
# embed a process-specific function address.
_capsule_name = ctypes.PYFUNCTYPE(ctypes.c_char_p, ctypes.py_object)(
    ('PyCapsule_GetName', ctypes.pythonapi))
_capsule_pointer = ctypes.PYFUNCTYPE(
    ctypes.c_void_p, ctypes.py_object, ctypes.c_char_p)(
    ('PyCapsule_GetPointer', ctypes.pythonapi))
_capsule = h3_latlng.__pyx_capi__['latlng_to_cell']
_H3_CELL = ctypes.CFUNCTYPE(
    ctypes.c_uint64, ctypes.c_double, ctypes.c_double, ctypes.c_int,
    ctypes.c_int)(_capsule_pointer(_capsule, _capsule_name(_capsule)))


# Resolve samples finest-to-coarsest, visiting only masked candidates.
# A mask with zero resolutions disables filtering for unsafe cell bounds.
# The Cython function uses Python objects to check for errors and so needs
# the GIL, which is fine since `compile` does not release it.
@compile(types.int32[:, :](
    types.float64[:, :], types.float64[:, :], types.int64[:],
    types.Tuple((types.float64, types.float64, types.boolean[:, :, :])),
    types.uint64[:], typeof(_H3_CELL)))
def _trace_cells(lons, lats, h3_res, masks, cells, cell_func):
    lon_origin, lat_origin, candidate_mask = masks
    index = Dict.empty(types.uint64, types.int64)
    for i, cell in enumerate(cells):
        index[cell] = i
    out = np.full(lons.shape, -1, np.int32)
    for res in h3_res:
        if res < 0 or res > 15:
            raise ValueError('Invalid H3 resolution')
    for i in range(len(lons)):
        for k in range(lons.shape[1]):
            lon, lat = lons[i, k], lats[i, k]
            # Validate before converting coordinates into raster indices.
            if not np.isfinite(lon) or not np.isfinite(lat):
                raise ValueError('Non-finite ray coordinates')
            y, x = 0, 0
            if len(candidate_mask):
                y = int(np.floor((lat - lat_origin) / MASK_STEP))
                x = int(np.floor((lon - lon_origin) / MASK_STEP))
                if (y < 0 or y >= candidate_mask.shape[1] or
                        x < 0 or x >= candidate_mask.shape[2]):
                    continue
            # Flag the (resolution, point) candidates worth an H3 lookup.
            for r in range(len(h3_res) - 1, -1, -1):
                if (len(candidate_mask) and
                        not candidate_mask[r, y, x]):
                    continue
                cell = cell_func(lat, lon, h3_res[r], 1)
                if cell == 1:  # not a valid H3 index: the error value
                    raise ValueError('H3 cell lookup failed')
                row = index.get(cell, -1)
                if row >= 0:
                    out[i, k] = row
                    break
    return out


# Accumulate float32 grid values in sample order, as in the original loop.
@compile('(i4[:, :], f4[:])')
def _path_sums(rows, values):
    sums = np.zeros(len(rows), values.dtype)
    for i in range(len(rows)):
        for row in rows[i]:
            if row >= 0:  # -1 means no matching cell
                sums[i] += values[row]
    return sums


# Resolve all fields on the same path grid with one raytrace per path.
# The h3 lookups are performed only for the points which may be in a
# stored cell, according to the masks (see _build_masks), since the
# other lookups would miss: the result is the same.
def _chord_midpoint_samples(lon1, lat1, dep1, lon2, lat2, dep2, npts):
    # NPTS midpoint samples along the straight Cartesian chord between
    # (lon1, lat1, dep1) and (lon2, lat2, dep2). Returns ((lons, lats,
    # depths) of shape (N, npts) and the chord length of shape (N,)).
    # Midpoint quadrature so each sample's weight (chord / npts) sums
    # to the chord length.
    xyz1 = spherical_to_cartesian(lon1, lat1, dep1)  # (N, 3)
    xyz2 = spherical_to_cartesian(lon2, lat2, dep2)
    delta = xyz2 - xyz1
    chord = np.linalg.norm(delta, axis=1)
    t = (np.arange(npts) + 0.5) / npts  # (npts,)
    xyz = xyz1[:, None, :] + t[None, :, None] * delta[:, None, :]
    n = xyz1.shape[0]
    lld = cartesian_to_spherical(xyz.reshape(n * npts, 3))
    return (lld[0].reshape(n, npts), lld[1].reshape(n, npts),
            lld[2].reshape(n, npts), chord)


def _raytrace_path_adjs(grids, hypo_lons, hypo_lats, site_lons, site_lats,
                        h3_res, masks=None, origin_depths=None,
                        site_depths=None):
    # Set some stores
    n_paths = len(hypo_lons)
    ra_per_path = {key: np.zeros(n_paths) for key in grids}
    reference_grid = grids["mean"]
    # Also accept string cell IDs from callers outside the engine.
    if reference_grid and isinstance(next(iter(reference_grid)), str):
        grids = {key: build_raytrace_grid(grid, grid.values())
                 for key, grid in grids.items()}
        reference_grid = grids["mean"]
    num_cells = len(reference_grid)
    if num_cells > MAX_GRID_CELLS:
        raise ValueError(
            f'Path adjustment grid has {num_cells:,} cells; '
            f'int32 row indices support at most {MAX_GRID_CELLS:,}')
    if masks is None:
        masks = _build_masks(reference_grid, h3_res)
    lon_origin, lat_origin, candidate_mask = masks
    if candidate_mask is None:  # no filtering
        candidate_mask = np.empty((0, 0, 0), bool)
        masks = (lon_origin, lat_origin, candidate_mask)
    cells = np.array(list(reference_grid), np.uint64)
    fields = {key: np.array([grid[cell] for cell in reference_grid],
                            dtype=np.float32)
              for key, grid in grids.items()}
    h3_res = np.array(h3_res, np.int64)
    use_3d = origin_depths is not None or site_depths is not None
    if origin_depths is None:
        origin_depths = np.zeros(n_paths)
    if site_depths is None:
        site_depths = np.zeros(n_paths)
    for slc in gen_slices(0, n_paths, PATH_BLOCKSIZE):
        # 3-D: midpoints of the Cartesian chord; cell-sum = chord length.
        # 2-D: surface great-circle, spacing = arc / (NPTS - 1).
        if use_3d:
            lons, lats, _, chord = _chord_midpoint_samples(
                site_lons[slc], site_lats[slc], site_depths[slc],
                hypo_lons[slc], hypo_lats[slc], origin_depths[slc], NPTS)
            spacing = chord / NPTS
        else:
            lons, lats, _ = npoints_between(
                site_lons[slc], site_lats[slc], site_depths[slc],
                hypo_lons[slc], hypo_lats[slc], origin_depths[slc], NPTS)
            spacing = geodetic_distance(
                lons[:, 0], lats[:, 0], lons[:, 1], lats[:, 1], dtype=float)
        # Get the cumulative correction based on distance traversed per
        # grid cell and the associated distance-based adjustment terms.
        # Each sample point resolves to one stored cell via finest-to-
        # coarsest h3 fallback; points with no stored cell contribute zero
        rows = _trace_cells(lons, lats, h3_res, masks, cells, _H3_CELL)
        # Store the total cumulative adjustment for the term
        for key, field in fields.items():
            # rows has one cell-row index per path sample (-1 means no hit);
            # field contains this adjustment value for each row in cells.
            ra_per_path[key][slc] = _path_sums(rows, field) * spacing

    return ra_per_path


def grid_lookup(grids, lats, lons, h3_res):
    """
    For each (lat, lon) pair resolve the h3 cell starting at the finest
    h3 resolution and falling back to coarser resolutions, returning the
    mean, SE and optional sigma adjustments for the given residual term.
    Locations outside all grid cells receive a correction of zero and are
    reported as not found in the ``_found`` key of the returned dict.

    :param grids:
        {key: {cell_id: value}} for one term/IMT, with a required "mean"
        key and optional "mean_se" and "sig" keys sharing its cell IDs.
    :param lats:
        Array of latitudes (either hypo or site lats, depending on term)
    :param lons:
        Array of longitudes (either hypo or site lons, depending on term)
    :param h3_res:
        Sorted list of h3 resolution levels (coarse to fine)
    :returns:
        {key: adjustment_vals}, each array of shape (len(lats),), plus a
        boolean ``_found`` mask of the same shape marking sites that
        matched at least one stored cell.
    """
    # Mean, SE and optional per-cell sigma share the same stored cell IDs.
    # Set arrays
    n = len(lats)
    values = {key: np.zeros(n) for key in grids}
    reference_grid = grids["mean"]
    found = np.zeros(n, dtype=bool)

    # Go over the h3 resolutions from finest to coarsest,
    # skipping locations already resolved at a finer level
    for res in reversed(h3_res):
        if found.all():
            break
        for i in np.where(~found)[0]:
            # Make a h3 cell for given hypo or site
            cell = h3.latlng_to_cell(lats[i], lons[i], res)
            if cell in reference_grid:
                # Assign each adjustment of the given term to the cell
                for key, grid in grids.items():
                    values[key][i] = grid[cell]
                found[i] = True

    values["_found"] = found
    return values


def adjust_sigma(sig_vals, cfg, sig_action, sig, tau, phi, found=None):
    """
    Apply the resolved per-cell or scalar sigma adjustment to its component.

    NOTE: Only one of grids[imt][term]["sig"]/sig_scalars can be populated
    per term/IMT - this is enforced when loading the grid cells.

    ``found`` is a boolean mask (per site) marking sites that matched a
    stored grid cell. It is used only for per-cell lookups; sites outside
    the grid keep their original sigma rather than being overwritten with
    the lookup zero. Scalar adjustments apply to every site.
    """
    # Get the component to modify: tau, phi or total sigma
    sig_comp = cfg["sig_comp_modified"]
    component = {"tau": tau, "phi": phi}.get(sig_comp, sig)
    per_cell = isinstance(sig_vals, np.ndarray) and found is not None
    mask = found if per_cell else slice(None)
    vals = sig_vals[mask] if per_cell else sig_vals

    # Adjust the selected component with the required action
    if sig_action == "replace":
        component[mask] = vals
    else:
        sign = -1 if sig_action == "sub" else 1
        component[mask] = np.sqrt(component[mask] ** 2 + sign * vals ** 2)

    # Recompute total sigma after adjusting tau or phi
    if sig_comp in ("tau", "phi"):
        sig[:] = np.sqrt(tau ** 2 + phi ** 2)


def _path_ray_coords(grid_data, ctx):
    # (origin_lons, origin_lats, origin_depths, site_depths); depths are
    # None under "epicentre" and arrays under "closest_rupture".
    if grid_data.get("path_ray_origin") == "closest_rupture":
        if not hasattr(ctx, "cdep"):
            raise ValueError(
                "path_ray_origin='closest_rupture' requires ctx.cdep; "
                "declare 'clon_clat' in REQUIRES_DISTANCES")
        if not np.all(np.isfinite(ctx.cdep)):
            raise ValueError("ctx.cdep has non-finite values")
        site_depths = getattr(ctx, "depth", np.zeros_like(ctx.cdep))
        return ctx.clon, ctx.clat, ctx.cdep, site_depths
    return ctx.hypo_lon, ctx.hypo_lat, None, None


# Resolve central mean, optional SE and per-cell sigma in one spatial search.
def _resolve_adjs(grid_data, cfg, term, imt, ctx):
    # Path-based terms are stored in the raytrace grids. Mean / SE
    # are both returned uncapped here; the path_cap (if set) is applied
    # to the per-branch total (central + eps*SE) in compute()
    if cfg["location"] == "path":
        grid = grid_data["raytrace_grids"].get(term, {}).get(imt)
        if grid is None:
            return {}
        grids = {"mean": grid}
        se_grid = grid_data["raytrace_se_grids"].get(term, {}).get(imt)
        if se_grid is not None:
            grids["mean_se"] = se_grid
        cache = grid_data.setdefault("raytrace_masks", {})
        if (term, imt) not in cache:
            cache[term, imt] = _build_masks(grid, grid_data["h3_res"])
        masks = cache[term, imt]
        lons, lats, origin_depths, site_depths = _path_ray_coords(
            grid_data, ctx)
        # Cell-sum equals the geometric 3-D chord length between the
        # endpoints - which coincides with unclipped Rrup under the
        # closest_rupture convention, not with any minimum_distance-
        # clipped ctx.rrup.
        return _raytrace_path_adjs(
            grids, lons, lats, ctx.lon, ctx.lat,
            grid_data["h3_res"], masks, origin_depths=origin_depths,
            site_depths=site_depths)

    # Hypo/site terms are stored as cell_id -> value dicts
    entry = grid_data["grids"].get(imt, {}).get(term, {})
    if not entry:
        return {}
    lats, lons = ((ctx.hypo_lat, ctx.hypo_lon) if cfg["location"] == "hypo"
                  else (ctx.lat, ctx.lon))
    return grid_lookup(entry, lats, lons, grid_data["h3_res"])


def compute_central(gsim, ctx: np.recarray, imts, mean_stds):
    """
    Compute the backbone and the central grid corrections, i.e. the
    part of the result which is independent from the epsilons.

    :param gsim:
        GridAdjustedGMPE instance

    Fill the output arrays in place, applying central mean and configured
    sigma adjustments. Branch-specific epsilon * mean_se shifts and path
    caps are applied later by apply_epsilons.

    :param ctx:
        Context recarray with rupture, site and distance fields required
        by the backbone GMM and spatial correction lookups.
    :param imts:
        Sequence of IMT instances, in output array row order.
    :param mean:
        Mean output array of shape (len(imts), len(ctx)).
    :param sig:
        Total standard deviation output array, same shape as mean.
    :param tau:
        Inter-event standard deviation output array, same shape as mean.
    :param phi:
        Intra-event standard deviation output array, same shape as mean.
    :returns:
        A dict {term: (mean_adj, se_adj, no_se)} for terms with mean
        data. mean_adj and se_adj have shape (len(imts), len(ctx)) and
        are zero where the term has no data for that IMT. no_se is a
        boolean array of shape (len(imts),) which is True for the IMTs
        that have mean data but no SE data.
    """
    mean, sig, tau, phi = mean_stds
    grid_data = gsim.grid_data
    gsim.gmpe.compute(ctx, imts, mean, sig, tau, phi)
    # term -> (mean_adj, se_adj, no_se): mean_adj and se_adj are arrays
    # of shape (len(imts), len(ctx)), zero where the term has no data;
    # no_se flags the IMTs with mean data but no SE data
    adj = {}
    for m, imt in enumerate(imts):
        # Apply each correction - example (term, cfg):
        #   term = 'dL2L'
        #   cfg  = {'location': 'hypo', 'sig_adjustment': 'sub',
        #           'sig_comp_modified': 'tau'}
        for term, cfg in grid_data["res_terms"].items():
            # Resolve central, SE and per-cell sigma together so each
            # branch only has to add its own eps * SE shift later
            adjs = _resolve_adjs(grid_data, cfg, term, str(imt), ctx)
            mean_adj, se_adj = adjs.get("mean"), adjs.get("mean_se")
            if mean_adj is None:
                # No central mean data for this term/IMT: skip correction
                continue
            if term not in adj:
                shape = (len(imts), len(ctx))
                adj[term] = (np.zeros(shape), np.zeros(shape),
                             np.zeros(len(imts), dtype=bool))
            adj[term][0][m] = mean_adj
            if se_adj is None:
                adj[term][2][m] = True
            else:
                adj[term][1][m] = se_adj
            # Central mean and sigma adjustments do not depend on
            # epsilon, so they are added here
            mean[m] += mean_adj
            sig_action = cfg.get("sig_adjustment", "none")
            if sig_action != "none":
                # Resolve sigma values - per-cell grid or scalar.
                # Per-cell values share the mean lookup; otherwise
                # use the scalar
                scalars = grid_data["sig_scalars"].get(str(imt), {})
                sig_vals = adjs.get("sig", scalars.get(term))
                # found is only present for per-cell sig lookups
                adjust_sigma(sig_vals, cfg, sig_action,
                             sig[m], tau[m], phi[m],
                             found=adjs.get("_found"))
    return adj


def _parse_short_period_bound(option, name):
    """
    Parse a ``short_period_cap``-style option into ``(anchor_imt, max_T)``.
    ``''`` or ``None`` returns ``('', 0.0)`` (disabled).
    """
    if option == '' or option is None:
        return '', 0.0
    if (isinstance(option, bool)
            or not isinstance(option, (tuple, list))
            or len(option) != 2):
        raise ValueError(
            f"{name} must be '' or an (anchor_imt, max_T) pair, got "
            f"{option!r}.")
    anchor_imt_str, max_T = str(option[0]), float(option[1])
    if max_T <= 0:
        raise ValueError(f"{name} max_T must be positive, got {max_T}.")
    anchor_T = imt_module.from_string(anchor_imt_str).period
    if anchor_T > max_T:
        raise ValueError(
            f"{name} anchor {anchor_imt_str!r} has period {anchor_T} s "
            f"above max_T {max_T} s.")
    return anchor_imt_str, max_T


def _parse_short_period_floor(option):
    """
    Parse ``short_period_floor`` into ``(mode, anchor_imt, max_T)`` with
    ``mode`` one of ``'off'``, ``'anchor'`` or ``'monotone'``. Accepts
    ``''`` (disabled), a positive float ``max_T`` (monotone over
    ``T <= max_T``), or an ``(anchor_imt, max_T)`` pair (floor against
    ``anchor_imt``). Bool, bare strings, dicts, NaN and ``inf`` raise so
    typos can't silently disable the floor.
    """
    if option == '' or option is None:
        return 'off', '', 0.0
    if isinstance(option, bool):
        raise ValueError(
            f"short_period_floor cannot be a bool; got {option!r}.")
    if isinstance(option, (int, float)):
        max_T = float(option)
        if not np.isfinite(max_T) or max_T <= 0:
            raise ValueError(
                "short_period_floor max_T must be a positive, finite "
                f"float; got {option!r}.")
        return 'monotone', '', max_T
    if isinstance(option, (tuple, list)):
        anchor, max_T = _parse_short_period_bound(
            option, 'short_period_floor')
        return ('off', '', 0.0) if not anchor else ('anchor', anchor, max_T)
    raise ValueError(
        "short_period_floor must be '', a positive float, or an "
        f"(anchor_imt, max_T) pair; got {option!r}.")


def _apply_short_period_bound(mean, imts, bound, combine, name):
    """
    Combine the anchor IMT's mean with every IMT at or below ``max_T``
    using ``combine`` (``np.maximum`` for a floor, ``np.minimum`` for a
    cap). Acts on the summed mean; adjustments stay untouched. ``bound``
    is the parsed ``(anchor_imt, max_T)`` pair; ``('', 0.0)`` disables.
    """
    anchor_imt_str, max_T = bound
    if not anchor_imt_str:
        return
    anchor_index = next(
        (m for m, imt in enumerate(imts) if imt.string == anchor_imt_str),
        None)
    if anchor_index is None:
        raise ValueError(f"{name} anchor {anchor_imt_str!r} not in imts.")
    anchor_mean = mean[anchor_index]
    for m, imt in enumerate(imts):
        if m != anchor_index and imt.period <= max_T:
            combine(mean[m], anchor_mean, out=mean[m])


def _apply_short_period_monotone(mean, imts, max_T):
    """
    Lift each short-period mean to the running maximum of the
    shorter-period means so the spectrum does not dip across periods
    at or below ``max_T``. Acts on the summed mean; adjustments stay
    untouched. ``max_T <= 0`` disables.
    """
    if max_T <= 0:
        return
    eligible = [m for m, imt in enumerate(imts) if imt.period <= max_T]
    if len(eligible) < 2:
        return
    order = sorted(eligible, key=lambda m: imts[m].period)
    running = mean[order[0]].copy()
    for m in order[1:]:
        np.maximum(mean[m], running, out=mean[m])
        running = mean[m]


def _check_epsilons_known(epsilons, known_terms):
    """
    Raise if ``epsilons`` contains terms not declared in the HDF5
    ``res_terms``. Rejects typos rather than silently using 0.0.
    """
    unknown = set(epsilons or {}) - set(known_terms)
    if unknown:
        raise ValueError(
            f"Unknown term(s) in epsilons: {sorted(unknown)}. "
            f"Known terms: {sorted(known_terms)}.")


def _required_parameters(res_terms, path_ray_origin):
    """
    Return the rupture/site/distance parameter sets the GSIM needs to
    declare, given the term locations and the ray origin convention.
    """
    locations = {cfg["location"] for cfg in res_terms.values()}
    invalid = locations - {"hypo", "site", "path"}
    if invalid:
        raise ValueError(
            f"Invalid location type(s) {sorted(invalid)} in res_terms "
            f"(must be 'hypo', 'site' or 'path').")
    rupture, distance, site = set(), set(), set()
    if locations & {"hypo"} or (
            "path" in locations and path_ray_origin == "epicentre"):
        rupture |= {'hypo_lat', 'hypo_lon'}
    if "path" in locations and path_ray_origin == "closest_rupture":
        # clon_clat populates ctx.clon / clat / cdep; the chord is
        # computed from those and ctx.lon / lat / depth, no rrup.
        distance |= {'clon_clat'}
    if locations & {"site", "path"}:
        site |= {'lat', 'lon'}
    return rupture, distance, site


def _check_sigma_adjustment_compat(res_terms, supported_std_dev_types):
    """
    Raise if any term requests a tau/phi adjustment but the underlying
    GSIM does not expose random-effects standard deviations.
    """
    needs_random = any(
        cfg.get("sig_adjustment", "none") != "none"
        and cfg.get("sig_comp_modified") in ("tau", "phi")
        for cfg in res_terms.values())
    if not needs_random:
        return
    required = {const.StdDev.INTER_EVENT, const.StdDev.INTRA_EVENT}
    if not required.issubset(supported_std_dev_types):
        raise ValueError(
            "Adjustments to tau and/or phi have been specified "
            "but the underlying GSIM does not support "
            "random-effects residuals.")


def apply_epsilons(gsim, ctx, imts, mean_stds, adj, epsilons, path_cap):
    """
    Add this branch's eps * mean_se shift to the central mean, then
    optionally floor the short-period mean against an anchor IMT.

    :param gsim: GridAdjustedGMPE instance
    :param ctx: the context
    :param adj: the dictionary returned by compute
    :param imts: sequence of IMT instances, in output array row order
    :param mean_stds: mean, sig, tau and phi arrays of shape (M, N)
    """
    mean = mean_stds[0]
    # The option is '' when the caller omits it
    epsilons = epsilons or {}
    # Rows without mean data hold zeros, so they contribute nothing to the
    # central mean. For path terms with path_cap set, clip the per-branch
    # total (central + eps*SE) so no single LT realisation's path
    # contribution can exceed the physical bound
    for term, (mean_adj, se_adj, no_se) in adj.items():
        eps = epsilons.get(term, 0.0)
        if eps != 0.0 and no_se.any():
            raise ValueError(
                f"Non-zero epsilon requested for term '{term}' but "
                f"per-cell '{term}_mean_se' dataset is missing for "
                f"IMT '{imts[np.argmax(no_se)]}'.")
        shift = eps * se_adj
        cfg = gsim.grid_data["res_terms"][term]
        if cfg["location"] == "path" and path_cap:
            # mean_adj was already added uncapped in compute_central;
            # replace it with the capped (central + eps*SE) total
            shift = np.clip(mean_adj + shift,
                            -path_cap, path_cap) - mean_adj
        mean += shift

    # Short-period floor / cap on the full predicted mean (backbone PSA
    # + every res_terms adjustment summed), after all shifts. Not a
    # per-adjustment clip: adjustments themselves are untouched.
    floor_mode, floor_anchor, floor_max_T = gsim.short_period_floor
    if floor_mode == 'anchor':
        _apply_short_period_bound(mean, imts, (floor_anchor, floor_max_T),
                                  np.maximum, "short_period_floor")
    elif floor_mode == 'monotone':
        _apply_short_period_monotone(mean, imts, floor_max_T)
    _apply_short_period_bound(mean, imts, gsim.short_period_cap,
                              np.minimum, "short_period_cap")


class GridAdjustedGMPE(GMPE):
    """
    A GSIM class that applies spatially-varying corrections stored in
    a hdf5 file of h3-gridded residual terms to the underlying GMM.

    The hdf5 file contains a root-level attribute that configures the
    adjustment behaviour:

    * res_terms: A JSON-encoded dict mapping each top-level group name (each
      key is a corrective term e.g. dL2L) to a sub-dict with one mandatory key:

      * location: How to resolve the correction spatially, with each look-up
                  resolving the location to a h3 cell, searching from finest
                  to coarsest resolution. If a location falls outside all
                  grid cells then a correction of zero is applied:

        * hypo = Use the rupture hypocentre (ctx.hypo_lat, ctx.hypo_lon)

        * site = Use the site location (ctx.lat, ctx.lon)

        * path = Use raytracing to apply a travel path effect (e.g. an
                 attenuation rate per km per intersected grid cell)

      * sig_adjustment (optional, default "none"): Whether to adjust the
        corresponding GMM sigma component. When not "none", one of the
        following must be present in each IMT group for that term:

        * A scalar adjustment (group attribute "{term}_sig") - one value
          applied uniformly across all hypocentres or sites.

        * A dataset named "{term}_sig" - one value per h3 cell, looked up
          spatially in the same way as the mean adjustment (hypo or site
          location; not supported yet for path-based terms).

        NOTE: Providing both a scalar adjustment and a cell-by-cell adjustment
        raises an error - you must select exactly 1 for each sigma correction.

        Adjustment actions:

        * none = Skip sigma adjustment (only apply mean correction - in
                 this case no "{term}_sig" need be specified).

        * sub = Subtract variance from given sigma component (reduce sigma)

        * add = Add variance to given sigma component (inflate sigma)

        * replace = Use this value instead for given sigma component

      * sig_comp_modified (required when sig_adjustment is not "none"): Which
        std-dev component to adjust for the given residual term:

        * tau = Adjust inter-event std dev

        * phi = Adjust intra-event std dev

        * sig = Adjust total std dev

    An optional per-cell dataset "{term}_mean_se" may also be present in
    each IMT group for a term. This is the SE on the fitted central
    mean adjustment, resolved alongside the central mean and only applied
    when a non-zero epsilon is supplied for that term via "epsilons".

    NOTE: The corrective terms (each key in the res_terms dict) are not
    fixed - the user can specify as they wish (e.g. only include dS2S).

    NOTE: Corrections are stored per term per IMT in the HDF5. If an IMT
    group is missing for a given term, no correction is applied for that
    IMT (no error is raised).

    NOTE: The h3 grid cell resolution can vary (i.e., densify) or be constant.

    NOTE: The h3 cell IDs (i.e. the grids) are looked-up on an IMT-by-IMT
    basis because the availability of data used to derive the corrections
    might vary with period.

    A "real" example of this hdf5 structure can be found in the unit tests
    associated with this mgmpe module:
    openquake/hazardlib/tests/gsim/mgmpe/data/test_grid_adjustments.hdf5

    A use case (from XML) can be found in the classical QA tests (there is
    also a readme visualising the h3 grids stored in the hdf5):
    oq-engine/openquake/qa_tests_data/classical/case_11/grid_adjustments.hdf5

    :param gmpe_name:
        The underlying GMM to apply the grid-based adjustments to.

    :param grid_hdf5_file:
        Path to the hdf5 file with gridded adjustments.

    :param epsilons:
        Optional dict of per-term epsilons, e.g.
        {"dL2L": -1.732, "dS2S": 0.0, "adj_per_km": 1.732}. Each term's mean
        is shifted by epsilon * mean_se using the per-cell SE stored under
        "{term}_mean_se" in the HDF5. Terms not in the dict default to
        epsilon = 0 (central only, no shift). A non-zero epsilon raises an
        error if the matching SE dataset is missing.

    :param path_cap:
        Optional per-branch cap (nat-log units) on the stacked per-ray path
        term (central + eps * SE) only, clipped to [-path_cap, +path_cap].
        Hypo/site terms (dL2L, dS2S) are unaffected. Use "" for no cap.
        A value of ln(2) ~ 0.693 bounds the multiplicative path factor at
        [0.5, 2.0] on every LT realisation. Useful for constraining long
        rays crossing many weakly-constrained cells, where the per-km
        shifts can stack into physically unrealistic path adjustments.

    :param realization_index:
        Optional integer selecting one posterior realization from a
        multi-realization HDF5. When the file stores a 2D dataset
        ``{term}_realizations`` of shape ``(n_cells, N)`` per term/IMT,
        this kwarg picks column ``realization_index`` as the mean
        adjustment for that term. The column is materialised at GSIM
        construction and cached per index, so a logic tree with one
        branch per column shares the HDF5 file and loads each column
        once per process.

        Accepted values:

        - ``""`` (default; this is the value gmmLT XML passes for an
          omitted kwarg) uses the 1D central mean.
        - ``None`` is accepted when the kwarg is set from Python; TOML
          and XML use ``""`` instead.
        - An ``int`` picks the corresponding column.
        - Floats, bools and non-int strings are rejected.

        Caller contract: column ordering of ``{term}_realizations`` is
        the file writer's responsibility. Column ``r`` must refer to the
        same posterior draw across every term, IMT and cell so one
        branch sees a coherent joint realization. Every ``..._realizations``
        dataset in a file must declare the same number of columns; a
        mismatch raises on load. The aleatory sigma attributes
        (``{term}_sig``) are shared across columns and are not perturbed
        by this kwarg.

        A non-None ``realization_index`` cannot be combined with any
        non-zero ``epsilons`` entry: a realization is already one sample
        from the posterior, so adding ``eps * mean_se`` on top of it
        would count the same uncertainty twice. Rejected at GSIM
        construction.

    :param short_period_floor:
        Lower bound on the final mean (backbone PSA plus every
        ``res_terms`` adjustment summed) at short periods. Two modes
        picked by the argument shape:

        - ``(anchor_imt, max_T)``: floor every IMT with
          ``T <= max_T`` at ``mean[anchor_imt]``. For example,
          ``("PGA", 0.1)`` stops any SA at ``T <= 0.1 s`` from
          dropping below PGA.
        - positive ``float`` ``max_T``: running max of the
          shorter-period means over every IMT with ``T <= max_T``.
          Prevents dips when adjustments wiggle between PGA and the
          peak. For example, ``0.1`` covers PGA, SA(0.01), ..., SA(0.1).

        ``''`` disables.

    :param short_period_cap:
        Upper bound on the final mean (same summed definition as the
        floor). ``(anchor_imt, max_T)`` caps every IMT with
        ``T <= max_T`` at ``mean[anchor_imt]``. For example,
        ``("SA(0.1)", 0.1)`` stops any SA at ``T <= 0.1 s`` from
        exceeding SA(0.1); combined with a PGA floor, short-period PSA
        is pinned to the PGA-SA(0.1) plateau. ``''`` disables.

    Floor and cap act on the summed total; they do NOT clip each
    ``res_terms`` adjustment in isolation.

    :param gmpe_options:
        Additional keyword arguments accepted by the model selected by
        ``gmpe_name``. In a logic tree, put them alongside ``gmpe_name``
        in the ``[GridAdjustedGMPE]`` table. For example, with
        ``gmpe_name = "BooreEtAl2014"``, the model accepts ``region``,
        ``sof``, ``sigma_mu_epsilon``, ``usgs_basin_scaling``, and
        ``cybershake_basin_adj``. To see the parameters and defaults for
        a different model, inspect ``registry[gmpe_name].__init__``.
    """
    # Req Params - set from underlying GMM via set_parameters()
    REQUIRES_SITES_PARAMETERS = set()
    REQUIRES_DISTANCES = set()
    REQUIRES_RUPTURE_PARAMETERS = set()
    DEFINED_FOR_INTENSITY_MEASURE_COMPONENT = ""
    DEFINED_FOR_INTENSITY_MEASURE_TYPES = set()
    DEFINED_FOR_STANDARD_DEVIATION_TYPES = {const.StdDev.TOTAL}
    DEFINED_FOR_TECTONIC_REGION_TYPE = ""
    DEFINED_FOR_REFERENCE_VELOCITY = None

    experimental = True # It's not extensively tested yet

    def __init__(self, gmpe_name, grid_hdf5_file, epsilons='',
                 path_cap='', realization_index='',
                 short_period_floor='', short_period_cap='',
                 **gmpe_options):

        # Instantiate the underlying GMM
        self.gmpe = registry[gmpe_name](**gmpe_options)
        self.set_parameters()

        # Normalise the realization index and reject combinations that
        # would double-count epistemic uncertainty on the mean.
        self.realization_index = _normalise_realization_index(
            realization_index)
        _check_double_count(self.realization_index, epsilons)

        # Load grid-based corrections from the hdf5; they are shared with
        # the other instances reading the same file. Like GMPETable, keep
        # the loaded data when pickling: extracted files may be gone.
        self.grid_data = get_residual_grids(
            grid_hdf5_file, realization_index=self.realization_index)

        # Per-ray path cap (in natural-log units).
        # An empty cap leaves the per-branch total unclipped.
        if path_cap != '' and path_cap <= 0:
            raise ValueError(
                f"path_cap must be positive (natural-log units) or empty, "
                f"got {path_cap!r}.")
        self.path_cap = path_cap

        # Short-period floor / cap on the final mean (see class docstring).
        self.short_period_floor = _parse_short_period_floor(
            short_period_floor)
        self.short_period_cap = _parse_short_period_bound(
            short_period_cap, "short_period_cap")

        # Per-term epsilons for epistemic SE shift (default 0.0 = central)
        _check_epsilons_known(epsilons, self.grid_data["res_terms"])

        # Expand REQUIRES_* parameter sets from term locations and ray
        # origin. Absent path_ray_origin attr falls back to "epicentre".
        path_ray_origin = self.grid_data.get(
            "path_ray_origin", "epicentre")
        rupture, distance, site = _required_parameters(
            self.grid_data["res_terms"], path_ray_origin)
        self.REQUIRES_RUPTURE_PARAMETERS = frozenset(
            self.REQUIRES_RUPTURE_PARAMETERS | rupture)
        self.REQUIRES_DISTANCES = frozenset(
            self.REQUIRES_DISTANCES | distance)
        self.REQUIRES_SITES_PARAMETERS = frozenset(
            self.REQUIRES_SITES_PARAMETERS | site)

        _check_sigma_adjustment_compat(
            self.grid_data["res_terms"],
            self.DEFINED_FOR_STANDARD_DEVIATION_TYPES)

    apply_adj = apply_epsilons

    compute_adj = compute_central
