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

from openquake.hazardlib import const
from openquake.baselib.general import gen_slices
from openquake.baselib.performance import compile
from openquake.hazardlib.geo.geodetic import npoints_between, geodetic_distance
from openquake.hazardlib.gsim.base import GMPE, registry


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


def _load_shared(hf, hdf5_path):
    """
    Load the parts of a grids HDF5 that do not depend on which realization
    is picked. Returns a dict with:

    - grids_shared: {imt: {term: {"sig": ..., "mean_se": ...}}} for
      hypo/site terms (empty entry when neither sig nor mean_se is present)
    - raytrace_se_grids: {term: {imt: {cell_id: val}}} for path terms
      with a mean_se dataset
    - raytrace_masks: empty dict, filled lazily on first use
    - sig_scalars: {imt: {term: float}} for scalar sigma attrs
    - resolutions: set of h3 resolutions seen in the file
    - res_terms: parsed res_terms JSON attr

    Cached once per file path so every realization selected from the same
    file shares the sigma dicts, SE grids, raytrace masks, h3 resolutions
    and term metadata.
    """
    res_terms = json.loads(hf.attrs["res_terms"])
    grids_shared = {}
    raytrace_se_grids = {}
    sig_scalars = {}
    resolutions = set()
    for term in res_terms:
        location = res_terms[term]["location"]
        sig_action = res_terms[term].get("sig_adjustment", "none")
        for imt_str in hf[term]:
            grids_shared.setdefault(imt_str, {})
            sig_scalars.setdefault(imt_str, {})
            grp = hf[term][imt_str]
            cell_ids = grp["cell_id"][:].astype(str)
            resolutions.update(h3.get_resolution(c) for c in cell_ids)
            if location != "path":
                grids_shared[imt_str].setdefault(term, {})
            if sig_action != "none":
                load_sigma_for_term(
                    grp, term, imt_str, location,
                    sig_action, cell_ids, grids_shared, sig_scalars)
            se_key = f"{term}_mean_se"
            if se_key in grp:
                se_vals = grp[se_key][:]
                if (not np.all(np.isfinite(se_vals))
                        or np.any(se_vals < 0)):
                    raise ValueError(
                        f"Negative or non-finite '{se_key}' for "
                        f"term '{term}', IMT '{imt_str}'")
                if location == "path":
                    raytrace_se_grids.setdefault(term, {})
                    raytrace_se_grids[term][imt_str] = \
                        build_raytrace_grid(cell_ids, se_vals)
                else:
                    grids_shared[imt_str][term]["mean_se"] = \
                        dict(zip(cell_ids, se_vals))
    return {
        "grids_shared": grids_shared,
        "raytrace_se_grids": raytrace_se_grids,
        "raytrace_masks": {},  # Lazy; sharing lets all rlz reuse one fill
        "sig_scalars": sig_scalars,
        "resolutions": resolutions,
        "res_terms": res_terms,
    }


def _validate_realization_stack(stack, cell_ids, realization_index,
                                  expected_n_rlz, realizations_key,
                                  hdf5_path, term, imt_str):
    """
    Validate one ``{term}_realizations`` dataset at the HDF5 boundary.

    Checks:

    - the dataset is 2D
    - its row count matches ``len(cell_ids)``
    - its column count matches the file-wide ``expected_n_rlz`` (which
      is None on the first dataset encountered and then enforced for
      every later term/IMT)
    - ``realization_index`` lies in ``[0, stack.shape[1])``

    Returns the dataset's second dimension so the caller can propagate
    ``expected_n_rlz`` across the file.
    """
    ctx = f"{hdf5_path} [{term}/{imt_str}] '{realizations_key}'"
    if stack.ndim != 2:
        raise ValueError(
            f"{ctx}: must be 2D (n_cells, n_realizations), "
            f"got ndim={stack.ndim}")
    if stack.shape[0] != len(cell_ids):
        raise ValueError(
            f"{ctx}: {stack.shape[0]} rows but 'cell_id' has "
            f"{len(cell_ids)}")
    if expected_n_rlz is not None and stack.shape[1] != expected_n_rlz:
        raise ValueError(
            f"{ctx}: {stack.shape[1]} columns but file declared "
            f"{expected_n_rlz}; every '<term>_realizations' must share "
            f"a single column count")
    if not 0 <= realization_index < stack.shape[1]:
        raise ValueError(
            f"{ctx}: realization_index={realization_index} out of range "
            f"for {stack.shape[1]} columns")
    return stack.shape[1]


def _load_realization_means(hf, res_terms, hdf5_path, realization_index):
    """
    Load only the per-realization pieces of a grids HDF5. Returns a dict
    with two keys:

    - grids_mean: {imt: {term: {"mean": {cell_id: val}}}} for hypo/site
      terms, built from either the 1D ``{term}`` dataset (when
      ``realization_index`` is None) or the r-th column of the 2D
      ``{term}_realizations`` dataset (when it is an int)
    - raytrace_grids: {term: {imt: {cell_id: val}}} for path terms, same
      per-column switch

    Enforces a single file-wide ``n_realizations`` across every term/IMT
    so a mismatched stack cannot silently misalign branches with the
    gmmLT. Everything else (sig, mean_se, scalars, metadata) comes from
    :func:`_load_shared`.
    """
    grids_mean = {}
    raytrace_grids = {}
    expected_n_rlz = None
    for term in res_terms:
        location = res_terms[term]["location"]
        for imt_str in hf[term]:
            grp = hf[term][imt_str]
            cell_ids = grp["cell_id"][:].astype(str)
            if realization_index is None:
                mean_vals = grp[term][:]
            else:
                realizations_key = f"{term}_realizations"
                if realizations_key not in grp:
                    raise ValueError(
                        f"{hdf5_path} [{term}/{imt_str}]: "
                        f"'{realizations_key}' missing; required when "
                        f"realization_index={realization_index}")
                stack = grp[realizations_key]
                expected_n_rlz = _validate_realization_stack(
                    stack, cell_ids, realization_index, expected_n_rlz,
                    realizations_key, hdf5_path, term, imt_str)
                mean_vals = stack[:, realization_index]
                if not np.all(np.isfinite(mean_vals)):
                    raise ValueError(
                        f"{hdf5_path} [{term}/{imt_str}] "
                        f"'{realizations_key}': non-finite values in "
                        f"column {realization_index}")
            if location == "path":
                raytrace_grids.setdefault(term, {})
                raytrace_grids[term][imt_str] = build_raytrace_grid(
                    cell_ids, mean_vals)
            else:
                grids_mean.setdefault(imt_str, {})
                grids_mean[imt_str][term] = {
                    "mean": dict(zip(cell_ids, mean_vals))}
    return {"grids_mean": grids_mean, "raytrace_grids": raytrace_grids}


def _compose_grid_data(shared, rlz_means):
    """
    Combine the output of :func:`_load_shared` and
    :func:`_load_realization_means` into the public 7-key grid_data dict
    returned by :func:`load_residual_grids`.

    The composed dict holds fresh nested dicts under ``grids`` and
    copies ``raytrace_grids`` from ``rlz_means``, but its ``sig`` /
    ``mean_se`` / ``raytrace_se_grids`` / ``raytrace_masks`` /
    ``sig_scalars`` / ``h3_res`` / ``res_terms`` entries are references
    into ``shared``. Multiple compositions over different realizations
    therefore share their realization-independent memory.
    """
    grids = {}
    imt_keys = set(shared["grids_shared"]) | set(rlz_means["grids_mean"])
    for imt_str in imt_keys:
        shared_imt = shared["grids_shared"].get(imt_str, {})
        rlz_imt = rlz_means["grids_mean"].get(imt_str, {})
        grids[imt_str] = {}
        for term in set(shared_imt) | set(rlz_imt):
            entry = dict(shared_imt.get(term, {}))  # sig / mean_se
            if term in rlz_imt:
                entry["mean"] = rlz_imt[term]["mean"]
            grids[imt_str][term] = entry
    return {
        "grids": grids,
        "raytrace_grids": rlz_means["raytrace_grids"],
        "raytrace_se_grids": shared["raytrace_se_grids"],
        "raytrace_masks": shared["raytrace_masks"],
        "sig_scalars": shared["sig_scalars"],
        "h3_res": sorted(shared["resolutions"]),
        "res_terms": shared["res_terms"],
    }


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
    Load the hdf5 residual grids into a dict with seven keys.

    * grids: nested per-cell lookups for hypo/site-based terms::

        {imt_str: {term: {"mean":    {cell_id: float},
                          "sig":     {cell_id: float},
                          "mean_se": {cell_id: float}}, ...}}

      "mean" comes from the 1D ``{term}`` dataset when ``realization_index``
      is None, or the r-th column of the 2D ``{term}_realizations`` dataset
      when it is an int. "sig" is present only when ``sig_adjustment`` is
      not "none" AND the sigma is given as a per-cell dataset named
      ``{term}_sig``. "mean_se" is present only when the HDF5 has a per-cell
      dataset ``{term}_mean_se`` (used by the epsilons kwarg of
      :class:`GridAdjustedGMPE`). Per-cell sigma is not supported for
      path-based terms.

    * raytrace_grids: H3 cell-id lookups for path-based terms::

        {term: {imt_str: {cell_id: val}, ...}}

      Stored per term per IMT because cell grids can differ across both.

    * raytrace_se_grids: same structure as raytrace_grids, holding the
      per-cell SE on the mean for path-based terms. Populated only when
      the HDF5 has a ``{term}_mean_se`` dataset.

    * raytrace_masks: per-h3-resolution lat/lon boxes where the path
      points may hit a cell of raytrace_grids::

        {(term, imt_str): (lon_origin, lat_origin, mask)}

      Starts empty and is filled on first use so masks are only built
      for the terms/IMTs the calculation actually touches.

    * sig_scalars: one sigma adjustment scalar per (IMT, term)::

        {imt_str: {term: float}}

      Populated when ``sig_adjustment`` is not "none" AND the sigma is
      given as a group attribute ``{term}_sig`` (scalar form).

      NOTE: sig_scalars and grids[imt][term]["sig"] are mutually exclusive
      for each term/IMT; having both raises.

    * h3_res: sorted (coarsest to finest) list of h3 resolutions, derived
      automatically from the cell IDs in the grids.

    * res_terms: dict mapping each term to its sub-dict with keys:

      - location (required): "hypo", "site" or "path".
      - sig_adjustment (optional, default "none"): "sub", "add", "replace"
        or "none". When not "none", a sigma value must be provided in the
        HDF5 for each IMT group as either a scalar group attribute
        ``{term}_sig`` or a per-cell dataset of the same name. Per-cell
        sigma lookup is not supported for path-based terms.
      - sig_comp_modified (required when sig_adjustment is not "none"):
        "tau", "phi" or "sig".

    :param hdf5_path:
        Path to the hdf5 containing the grid-based adjustments.
    :param realization_index:
        Optional int selecting the r-th column of each term's
        ``{term}_realizations`` 2D dataset in place of the 1D central
        mean. ``None`` or ``""`` (default) uses the central mean. See
        :class:`GridAdjustedGMPE` for the full TOML/XML conventions and
        the column-ordering caller contract. Floats and bools are
        rejected; shape mismatches, out-of-range indices and non-finite
        column values raise with the file path, term and IMT in context.
    """
    realization_index = _normalise_realization_index(realization_index)
    with h5py.File(hdf5_path, "r") as hf:
        shared = _load_shared(hf, hdf5_path)
        rlz_means = _load_realization_means(
            hf, shared["res_terms"], hdf5_path, realization_index)
    return _compose_grid_data(shared, rlz_means)


# Two-level process-wide cache keyed by file stat signature.
#
# _SHARED_CACHE[(path, mtime, ctime, size)] holds the realization-independent
# pieces (sig datasets, mean_se grids, raytrace_se_grids, lazily filled
# raytrace_masks, sig_scalars, h3 resolutions, res_terms). It is loaded once
# per file and reused by every realization that reads the same file.
#
# _GRID_CACHE[(path, mtime, ctime, size, realization_index)] holds the
# composed public grid_data dict. Its inner ``sig`` / ``mean_se`` / se_grids
# / masks / scalars / h3_res / res_terms entries reference the shared cache
# (no copies). Only the per-cell ``mean`` dicts and raytrace_grids are
# duplicated across realization entries.
#
# For the SAM job two files occupy about 8 MB at N=1 after loading (20 MB
# with masks for all 26 IMTs); adding N realizations grows the cache by
# the per-cell mean dicts only, not by the sigma or SE grids.
_SHARED_CACHE = {}
_GRID_CACHE = {}


def get_residual_grids(hdf5_path, realization_index=None):
    """
    Cached wrapper around :func:`load_residual_grids`: the result is
    loaded once per process and shared between callers.

    Two-level cache:

    - ``_SHARED_CACHE`` is keyed by the file stat signature and holds
      the realization-independent pieces (sig datasets, mean_se grids,
      raytrace_se_grids, lazily filled raytrace_masks, sig_scalars, h3
      resolutions, res_terms).
    - ``_GRID_CACHE`` is keyed by the same stat signature plus the
      normalised ``realization_index`` and holds the composed public
      dict. Its realization-independent inner entries reference the
      ``_SHARED_CACHE`` entry rather than duplicating it.

    A changed file (different stat signature) is loaded again; distinct
    realization columns on the same file are cached separately but
    share the realization-independent memory. Callers must not modify
    the returned object (apart from the lazily filled raytrace_masks).

    :param hdf5_path:
        Path to the hdf5 containing the grid-based adjustments.
    :param realization_index:
        Optional int selecting the r-th column of each term's
        ``{term}_realizations`` dataset in place of the 1D central mean.
        Normalised through :func:`_normalise_realization_index`, so
        floats, bools and non-int strings are rejected here too.
    """
    realization_index = _normalise_realization_index(realization_index)
    path = os.path.abspath(hdf5_path)
    stat = os.stat(path)
    shared_key = (path, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
    rlz_key = (*shared_key, realization_index)
    if rlz_key in _GRID_CACHE:
        return _GRID_CACHE[rlz_key]
    with h5py.File(path, "r") as hf:
        if shared_key not in _SHARED_CACHE:
            _SHARED_CACHE[shared_key] = _load_shared(hf, path)
        shared = _SHARED_CACHE[shared_key]
        rlz_means = _load_realization_means(
            hf, shared["res_terms"], path, realization_index)
    _GRID_CACHE[rlz_key] = _compose_grid_data(shared, rlz_means)
    return _GRID_CACHE[rlz_key]


def raytrace_path_adj(grid, hypo_lons, hypo_lats, site_lons, site_lats,
                      h3_res):
    """
    For each epicentre-to-site path (travel path) apply an adjustment based
    on the distance traversed through each (h3) grid cell. A conventional
    example would be if the user had a grid with an attenuation rate per km
    within each grid cell. The function will compute the distance through
    that cell, and retrieve a correction proportional to this distance to
    mean ground-motion.

    :param grid:
        {cell_id: per_km_adj_value} for a single term and given imt
    :param hypo_lons:
        Array of hypocentre longitudes
    :param hypo_lats:
        Array of hypocentre latitudes
    :param site_lons:
        Array of site longitudes
    :param site_lats:
        Array of site latitudes
    :param h3_res:
        Sorted list of h3 resolution levels (coarse to fine) present
        in the stored grid; iterated finest-to-coarsest at lookup.
    :returns:
        adjustment_vals array of shape (len(hypo_lons),)
    """
    return _raytrace_path_adjs(
        {"mean": grid}, hypo_lons, hypo_lats, site_lons, site_lats,
        h3_res)["mean"]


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
def _raytrace_path_adjs(grids, hypo_lons, hypo_lats, site_lons, site_lats,
                        h3_res, masks=None):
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
    for slc in gen_slices(0, n_paths, PATH_BLOCKSIZE):
        # Discretise the lines in batches, keeping the original endpoints.
        lons, lats, _ = npoints_between(
            site_lons[slc], site_lats[slc], 0.,
            hypo_lons[slc], hypo_lats[slc], 0., NPTS)
        # Distance between consecutive discretised points along the path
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
    Locations outside all grid cells receive a correction of zero.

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
        {key: adjustment_vals}, each array of shape (len(lats),)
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

    return values


def adjust_sigma(sig_vals, cfg, sig_action, sig, tau, phi):
    """
    Apply the resolved per-cell or scalar sigma adjustment to its component.

    NOTE: Only one of grids[imt][term]["sig"]/sig_scalars can be populated
    per term/IMT - this is enforced when loading the grid cells.
    """
    # Get the component to modify: tau, phi or total sigma
    sig_comp = cfg["sig_comp_modified"]
    component = {"tau": tau, "phi": phi}.get(sig_comp, sig)

    # Adjust the selected component with the required action
    if sig_action == "replace":
        component[:] = sig_vals
    else:
        sign = -1 if sig_action == "sub" else 1
        component[:] = np.sqrt(component ** 2 + sign * sig_vals ** 2)

    # Recompute total sigma after adjusting tau or phi
    if sig_comp in ("tau", "phi"):
        sig[:] = np.sqrt(tau ** 2 + phi ** 2)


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
        return _raytrace_path_adjs(
            grids, ctx.hypo_lon, ctx.hypo_lat, ctx.lon, ctx.lat,
            grid_data["h3_res"], masks)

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
                adjust_sigma(sig_vals, cfg, sig_action,
                             sig[m], tau[m], phi[m])
    return adj


def apply_epsilons(gsim, ctx, imts, mean_stds, adj, epsilons, path_cap):
    """
    Add this branch's eps * mean_se shift to the central mean.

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
                 path_cap='', realization_index='', **gmpe_options):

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

        # Per-term epsilons for epistemic SE shift (default 0.0 = central)
        unknown = set(epsilons or {}) - set(self.grid_data["res_terms"])
        if unknown:
            # Reject typos rather than silently falling back to default
            raise ValueError(
                f"Unknown term(s) in epsilons: {sorted(unknown)}. "
                f"Known terms: {sorted(self.grid_data['res_terms'])}.")

        # Validate location assignments and expand the required
        # rupture/site parameter sets accordingly
        locations = {cfg["location"]
                     for cfg in self.grid_data["res_terms"].values()}
        invalid = locations - {"hypo", "site", "path"}
        if invalid:
            raise ValueError(
                f"Invalid location type(s) {sorted(invalid)} in res_terms "
                f"(must be 'hypo', 'site' or 'path').")
        # Add hypo lon/lat for hypo-based lookups and raytracing endpoints
        if locations & {"hypo", "path"}:
            self.REQUIRES_RUPTURE_PARAMETERS = frozenset(
                self.REQUIRES_RUPTURE_PARAMETERS | {'hypo_lat', 'hypo_lon'})
        # Add site lat/lon for site-based lookups and raytracing endpoints
        if locations & {"site", "path"}:
            self.REQUIRES_SITES_PARAMETERS = frozenset(
                self.REQUIRES_SITES_PARAMETERS | {'lat', 'lon'})

        # Ensure inter/intra-event std devs are computed by the base GSIM
        if any(cfg.get("sig_adjustment", "none") != "none"
               and cfg.get("sig_comp_modified") in ("tau", "phi")
               for cfg in self.grid_data["res_terms"].values()):
            required = {const.StdDev.INTER_EVENT, const.StdDev.INTRA_EVENT}
            # Raise error if not a random-effects GSIM
            if not required.issubset(
                    self.DEFINED_FOR_STANDARD_DEVIATION_TYPES):
                raise ValueError(
                    "Adjustments to tau and/or phi have been specified "
                    "but the underlying GSIM does not support "
                    "random-effects residuals.")

    apply_adj = apply_epsilons

    compute_adj = compute_central
