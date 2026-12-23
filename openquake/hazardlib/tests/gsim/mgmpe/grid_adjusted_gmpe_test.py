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
import json
import os
import sys
import pickle
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock, skipIf
from pathlib import Path
import h3
import h5py
import numpy as np

from openquake.baselib import hdf5
from openquake.hazardlib import valid
from openquake.hazardlib.contexts import simple_cmaker
from openquake.hazardlib.geo import Point, Line
from openquake.hazardlib.geo.geodetic import spherical_to_cartesian
from openquake.hazardlib.geo.mesh import Mesh
from openquake.hazardlib.geo.surface import SimpleFaultSurface
from openquake.hazardlib.imt import PGA, SA
from openquake.hazardlib.site import SiteCollection
from openquake.hazardlib.source.rupture import BaseRupture
from openquake.hazardlib.gsim.mgmpe import grid_adjusted_gmpe as mod
from openquake.hazardlib.gsim.mgmpe.grid_adjusted_gmpe import (
    GridAdjustedGMPE,
    grid_lookup,
    load_residual_grids,
    raytrace_path_adj,
)
from openquake.hazardlib.gsim.mgmpe.modifiable_gmpe import ModifiableGMPE
from openquake.hazardlib.gsim_lt import GsimLogicTree

aae = np.testing.assert_array_almost_equal

DATA_DIR = os.path.join(os.path.dirname(__file__), "data")
# Test file uses replacement adjustment method on tau (scalar, IMT-varying)
# and subtract adjustment method on phi (per-cell dS2S + scalar adj_per_km,
# both IMT-varying), with h3 resolutions of 2, 3, 4
GRID_HDF5 = os.path.join(DATA_DIR, "test_grid_adjustments.hdf5")

# Test inputs
BASE, GRID = 0, 1 # Integers of results for original vs modified GSIM
BASE_GSIM = "AkkarEtAlRjb2014"
IMTS = ["PGA", "SA(0.5)", "SA(1.0)"]
LATS = np.array([0.0, 10.0, 20.0, 40.0])
LONS = np.array([0.0, 10.0, 20.0, 40.0])
DP = 4

# Per-IMT mean arrays
DL2L_MEAN_PER_CELL = [
    np.array([0.05, 0.10, 0.15, 0.20]),  # PGA
    np.array([0.04, 0.08, 0.12, 0.16]),  # SA(0.5)
    np.array([0.03, 0.06, 0.09, 0.12]),  # SA(1.0)
]
DS2S_MEAN_PER_CELL = [
    np.array([-0.10, -0.15, -0.20, -0.25]),  # PGA
    np.array([-0.08, -0.12, -0.16, -0.20]),  # SA(0.5)
    np.array([-0.06, -0.09, -0.12, -0.15]),  # SA(1.0)
]

# Scalar dL2L sigma per IMT
DL2L_SIG = [0.04, 0.03, 0.02]  # PGA, SA(0.5), SA(1.0)

# Per-cell dS2S sigma array per IMT
DS2S_SIG_PER_CELL = [
    np.array([0.04, 0.06, 0.08, 0.10]),  # PGA
    np.array([0.03, 0.05, 0.07, 0.08]),  # SA(0.5)
    np.array([0.03, 0.04, 0.05, 0.06]),  # SA(1.0)
]

# Scalar adj_per_km sigma per IMT
ATT_SIG = [0.00112, 0.00148, 0.00158]  # PGA, SA(0.5), SA(1.0)

EXPECTED_PATH_ADJ = [
    np.array([0., 1.15658587, 2.2321576, 1.21456404]),  # PGA
    np.array([0., 1.18827316, 2.0120857, 1.33602045]),  # SA(0.5)
    np.array([0., 0.83971303, 2.13784103, 0.91092302]), # SA(1.0)
]

# Per-IMT expected mean diff: hypo always in cell 0 for dL2L, sites vary
EXPECTED_MEAN_DIFFS = [
    DL2L_MEAN_PER_CELL[m][0] +
    DS2S_MEAN_PER_CELL[m] +
    EXPECTED_PATH_ADJ[m] for m in range(len(IMTS))
]

# Per-cell SE of the mean for each term/IMT, matching the datasets
# written to test_grid_adjustments.hdf5
DL2L_SE_PER_CELL = [
    np.array([0.010, 0.015, 0.020, 0.025]),  # PGA
    np.array([0.008, 0.012, 0.016, 0.020]),  # SA(0.5)
    np.array([0.006, 0.009, 0.012, 0.015]),  # SA(1.0)
]
DS2S_SE_PER_CELL = [
    np.array([0.020, 0.025, 0.030, 0.035]),  # PGA
    np.array([0.016, 0.020, 0.024, 0.028]),  # SA(0.5)
    np.array([0.012, 0.015, 0.018, 0.021]),  # SA(1.0)
]
EXPECTED_PATH_SE_ADJ = [
    np.array([0., 0.115658587, 0.22321576, 0.121456404]),  # PGA
    np.array([0., 0.118827316, 0.20120857, 0.133602045]),  # SA(0.5)
    np.array([0., 0.083971303, 0.213784103, 0.091092302]), # SA(1.0)
]


class _GridAdjustedBase(unittest.TestCase):
    """Shared helpers for every GridAdjustedGMPE test class.

    Carries no ``test_*`` methods so the collector finds nothing to run
    from the base itself.
    """

    def _make_ctx(self, cmaker, **overrides):
        # Build the shared test context, allowing scenario-specific values.
        defaults = dict(mag=6.0, rake=0.0, hypo_depth=10.0, vs30=760.0,
                        rrup=np.array([10.0, 20.0, 30.0, 50.0]),
                        rjb=np.array([10.0, 20.0, 30.0, 50.0]),
                        lat=LATS, lon=LONS, hypo_lat=0.0, hypo_lon=0.0)
        defaults.update(overrides)
        ctx = cmaker.new_ctx(len(LATS))
        for k, v in defaults.items():
            setattr(ctx, k, v)
        return ctx

    def _get_mean_stds(self, imts, epsilons='', path_cap=''):
        # Compute the mean and std devs from grid adjusted GMM and base GMM
        base = valid.gsim(BASE_GSIM)
        adj = GridAdjustedGMPE(gmpe_name=BASE_GSIM, grid_hdf5_file=GRID_HDF5,
                               epsilons=epsilons, path_cap=path_cap)
        cmaker = simple_cmaker([base, adj], imts)
        return cmaker.get_mean_stds([self._make_ctx(cmaker)])

    def _grid_with_path_ray_origin(self, value):
        # Return a copy of GRID_HDF5 with path_ray_origin set; registers
        # tempdir and grid-cache cleanup via addCleanup.
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        dst = os.path.join(tmp, "grid.hdf5")
        shutil.copy(GRID_HDF5, dst)
        with h5py.File(dst, "a") as hf:
            hf.attrs["path_ray_origin"] = value
        mod._GRID_CACHE.clear()
        self.addCleanup(mod._GRID_CACHE.clear)
        return dst

    def _integrated_length(self, hypo_lon, hypo_lat, origin_depth,
                            site_lon, site_lat, site_depth=0.0):
        # One res-0 cell at value -1 so adj = -1 * integrated_length_km.
        cell = h3.latlng_to_cell(
            0.5 * (hypo_lat + site_lat),
            0.5 * (hypo_lon + site_lon), 0)
        adj = raytrace_path_adj(
            {cell: -1.0},
            np.array([hypo_lon]), np.array([hypo_lat]),
            np.array([site_lon]), np.array([site_lat]), [0],
            origin_depths=np.array([origin_depth]),
            site_depths=np.array([site_depth]))
        return float(-adj[0])


class GridLookupAndRaytraceTest(_GridAdjustedBase):
    """Spatial helper functions: grid_lookup and raytrace_path_adj."""

    def test_grid_lookup(self):
        # Check correct values returned when searching loaded grid for
        # both a hypo-based term (dL2L) and a site-based term (dS2S)
        gd = load_residual_grids(GRID_HDF5)
        mu_dl2l = grid_lookup(
            gd["grids"]["PGA"]["dL2L"],
            LATS, LONS, gd["h3_res"])
        aae(mu_dl2l["mean"], DL2L_MEAN_PER_CELL[0], decimal=DP)
        mu_ds2s = grid_lookup(
            gd["grids"]["PGA"]["dS2S"],
            LATS, LONS, gd["h3_res"])
        aae(mu_ds2s["mean"], DS2S_MEAN_PER_CELL[0], decimal=DP)
        # Check that zero is returned for out-of-bounds coords
        mu = grid_lookup(
            gd["grids"]["PGA"]["dL2L"],
            np.array([-80.0]), np.array([170.0]), gd["h3_res"])
        for vals in mu.values():
            aae(vals, 0.0)

    def test_raytrace_path_adj(self):
        # Check raytracing for all IMTs
        gd = load_residual_grids(GRID_HDF5)
        for m, imt in enumerate(IMTS):
            adjs = raytrace_path_adj(
                gd["raytrace_grids"]["adj_per_km"][imt],
                np.zeros(len(LONS)), np.zeros(len(LATS)),
                LONS, LATS, gd["h3_res"],
            )
            aae(adjs, EXPECTED_PATH_ADJ[m], decimal=DP)

    def test_raytrace_3d_cell_sum_equals_expected_chord(self):
        # Vertical rays: cell-sum = (origin_depth - site_depth).
        # Oblique ray: cell-sum = 3-D Cartesian chord.
        cases = [
            # (hypo_lon, hypo_lat, origin_depth, site_lon, site_lat,
            #  site_depth, expected)
            (0.0, 0.0, 30.0, 0.0, 0.0, 0.0, 30.0),
            (0.0, 0.0, 30.0, 0.0, 0.0, 5.0, 25.0),
        ]
        xyz_o = spherical_to_cartesian(
            np.array([0.0]), np.array([0.0]), np.array([30.0]))
        xyz_s = spherical_to_cartesian(
            np.array([1.0]), np.array([0.0]), np.array([0.0]))
        cases.append((0.0, 0.0, 30.0, 1.0, 0.0, 0.0,
                      float(np.linalg.norm(xyz_o - xyz_s))))
        for *geom, expected in cases:
            with self.subTest(geom=geom):
                self.assertAlmostEqual(
                    self._integrated_length(*geom), expected, places=4)

    def test_raytrace_3d_multi_cell_sum_equals_geometric_chord(self):
        # A buried oblique ray that crosses several res-6 cells. Build
        # a grid covering every cell its midpoint samples visit, each at
        # value -1; the cell-sum must equal the geometric 3-D chord
        # (independent of the number of cells crossed).
        hypo_lon, hypo_lat, hypo_dep = 0.0, 0.0, 30.0
        site_lon, site_lat, site_dep = 1.0, 0.0, 0.0
        lons, lats, _, _ = mod._chord_midpoint_samples(
            np.array([site_lon]), np.array([site_lat]),
            np.array([site_dep]),
            np.array([hypo_lon]), np.array([hypo_lat]),
            np.array([hypo_dep]), mod.NPTS)
        res = 6
        grid = {h3.latlng_to_cell(float(la), float(lo), res): -1.0
                for lo, la in zip(lons[0], lats[0])}
        self.assertGreater(len(grid), 1)  # confirms multiple cells
        xyz_o = spherical_to_cartesian(
            np.array([hypo_lon]), np.array([hypo_lat]),
            np.array([hypo_dep]))
        xyz_s = spherical_to_cartesian(
            np.array([site_lon]), np.array([site_lat]),
            np.array([site_dep]))
        expected = float(np.linalg.norm(xyz_o - xyz_s))
        adj = raytrace_path_adj(
            grid, np.array([hypo_lon]), np.array([hypo_lat]),
            np.array([site_lon]), np.array([site_lat]), [res],
            origin_depths=np.array([hypo_dep]),
            site_depths=np.array([site_dep]))
        self.assertAlmostEqual(float(-adj[0]), expected, places=4)

    def test_raytrace_3d_midpoint_sampling_converges(self):
        # Fixed grid, distinct value per cell: raising NPTS must shrink
        # the error toward the high-NPTS reference.
        hypo_lon, hypo_lat, hypo_dep = 0.0, 0.0, 30.0
        site_lon, site_lat, site_dep = 3.0, 0.0, 0.0
        res = 5
        ref_npts = 5000
        lons_hi, lats_hi, _, _ = mod._chord_midpoint_samples(
            np.array([site_lon]), np.array([site_lat]),
            np.array([site_dep]),
            np.array([hypo_lon]), np.array([hypo_lat]),
            np.array([hypo_dep]), ref_npts)
        cells = list(dict.fromkeys(
            h3.latlng_to_cell(float(la), float(lo), res)
            for lo, la in zip(lons_hi[0], lats_hi[0])))
        self.assertGreater(len(cells), 2)
        grid = {c: -(i + 1.0) for i, c in enumerate(cells)}
        self.addCleanup(setattr, mod, 'NPTS', mod.NPTS)

        def adj_at_npts(npts):
            mod.NPTS = npts
            return float(raytrace_path_adj(
                grid,
                np.array([hypo_lon]), np.array([hypo_lat]),
                np.array([site_lon]), np.array([site_lat]), [res],
                origin_depths=np.array([hypo_dep]),
                site_depths=np.array([site_dep]))[0])
        ref = adj_at_npts(ref_npts)
        errs = [abs(adj_at_npts(n) - ref) for n in (100, 400, 1600)]
        self.assertGreater(errs[0], errs[1])
        self.assertGreater(errs[1], errs[2])
        self.assertLess(errs[2], 0.001 * abs(ref))

    def test_raytrace_masks_are_exact(self):
        # The h3 lookups skipped thanks to the masks must all be misses,
        # so the results must be identical to the ones without masks
        gd = load_residual_grids(GRID_HDF5)
        rng = np.random.default_rng(42)
        slo, sla, hlo, hla = rng.uniform(-5., 45., (4, 300))
        nomask = (0., 0., None)
        for imt in IMTS:
            grids = {"mean": gd["raytrace_grids"]["adj_per_km"][imt]}
            masks = mod._build_masks(grids["mean"], gd["h3_res"])
            exp = mod._raytrace_path_adjs(
                grids, hlo, hla, slo, sla, gd["h3_res"], nomask)["mean"]
            got = mod._raytrace_path_adjs(
                grids, hlo, hla, slo, sla, gd["h3_res"], masks)["mean"]
            self.assertGreater(np.count_nonzero(exp), 0)
            np.testing.assert_array_equal(got, exp)

    def test_shared_lookup_fallback_and_zero_mean(self):
        # A zero mean in a fine cell still selects its SE/sigma; a nearby
        # point falls back to the parent, and an uncovered point gets zero.
        fine = mod.h3.latlng_to_cell(10.0, 20.0, 4)
        parent = mod.h3.cell_to_parent(fine, 2)
        sibling = next(cell for cell in mod.h3.cell_to_children(parent, 4)
                       if cell != fine)
        lats, lons = np.array([
            mod.h3.cell_to_latlng(fine), mod.h3.cell_to_latlng(sibling),
            (-80.0, 170.0)]).T
        grids = {"mean": {fine: 0.0, parent: 1.0},
                 "mean_se": {fine: 0.1, parent: 0.2},
                 "sig": {fine: 0.3, parent: 0.4}}
        adjs = grid_lookup(grids, lats, lons, [2, 3, 4])
        aae(adjs["mean"], [0.0, 1.0, 0.0])
        aae(adjs["mean_se"], [0.1, 0.2, 0.0])
        aae(adjs["sig"], [0.3, 0.4, 0.0])


class PathRayOriginTest(_GridAdjustedBase):
    """Path ray origin convention (epicentre vs closest_rupture)."""

    def test_path_ray_origin_default_is_epicentre(self):
        # No attr -> load as "epicentre" with hypo_lat/hypo_lon required.
        gd = load_residual_grids(GRID_HDF5)
        self.assertEqual(gd["path_ray_origin"], "epicentre")
        adj = GridAdjustedGMPE(gmpe_name=BASE_GSIM,
                               grid_hdf5_file=GRID_HDF5)
        self.assertIn("hypo_lat", adj.REQUIRES_RUPTURE_PARAMETERS)
        self.assertIn("hypo_lon", adj.REQUIRES_RUPTURE_PARAMETERS)
        self.assertNotIn("clon_clat", adj.REQUIRES_DISTANCES)

    def test_path_ray_origin_invalid_value_raises(self):
        # Unrecognised attr is rejected at load, not silently defaulted.
        dst = self._grid_with_path_ray_origin("wrong_value")
        with self.assertRaises(ValueError) as cm:
            load_residual_grids(dst)
        self.assertIn("path_ray_origin", str(cm.exception))
        self.assertIn("wrong_value", str(cm.exception))

    def test_closest_rupture_declares_clon_clat_not_depth(self):
        # Under closest_rupture the wrapper declares clon_clat but not
        # rrup (the chord is computed geometrically from endpoints)
        # and not 'depth' (SiteCollection carries that as a built-in
        # geometric field).
        dst = self._grid_with_path_ray_origin("closest_rupture")
        adj = GridAdjustedGMPE(gmpe_name=BASE_GSIM, grid_hdf5_file=dst)
        self.assertIn("clon_clat", adj.REQUIRES_DISTANCES)
        self.assertNotIn("depth", adj.REQUIRES_SITES_PARAMETERS)
        sites = SiteCollection.from_points(
            [0.1, 0.2, 0.3], [0.0, 0.0, 0.0],
            req_site_params=adj.REQUIRES_SITES_PARAMETERS)
        self.assertIn('depth', sites.array.dtype.names)

    def test_path_ray_coords_site_depth(self):
        # With ctx.depth -> site_depths = ctx.depth; without it -> zeros.
        grid_data = {"path_ray_origin": "closest_rupture"}
        base = dict(clon=np.array([0.0, 0.0]),
                    clat=np.array([0.0, 0.0]),
                    cdep=np.array([30.0, 20.0]))
        for extra, expected in [
                ({'depth': np.array([5.0, 7.0])}, [5.0, 7.0]),
                ({}, [0.0, 0.0])]:
            with self.subTest(extra=extra):
                _, _, _, site_depths = mod._path_ray_coords(
                    grid_data, SimpleNamespace(**base, **extra))
                aae(site_depths, expected)

    def test_closest_rupture_requires_cdep_on_ctx(self):
        # _resolve_adjs must reject ctx missing cdep or carrying NaN
        # rather than silently computing a horizontal ray.
        dst = self._grid_with_path_ray_origin("closest_rupture")
        gd = load_residual_grids(dst)
        cfg = gd["res_terms"]["adj_per_km"]
        n = len(LONS)
        base = dict(clon=np.zeros(n), clat=np.zeros(n),
                    lon=LONS, lat=LATS)
        for case, ctx_fields, msg in [
                ("missing", {}, "cdep"),
                ("nan", {"cdep": np.array([10, np.nan, 10, 10])},
                 "non-finite")]:
            with self.subTest(case=case):
                ctx = SimpleNamespace(**base, **ctx_fields)
                with self.assertRaises(ValueError) as cm:
                    mod._resolve_adjs(gd, cfg, "adj_per_km", "PGA", ctx)
                self.assertIn(msg, str(cm.exception))

    def test_closest_rupture_compute_end_to_end(self):
        # Full compute() under closest_rupture: mean[GRID] - mean[BASE]
        # must equal dL2L + dS2S + the 3-D integrated path adjustment.
        dst = self._grid_with_path_ray_origin("closest_rupture")
        gd = load_residual_grids(dst)
        base = valid.gsim(BASE_GSIM)
        adj = GridAdjustedGMPE(gmpe_name=BASE_GSIM, grid_hdf5_file=dst)
        cmaker = simple_cmaker([base, adj], IMTS)
        # _init_sites exposes clon/clat/cdep/depth as recarray fields.
        sites = SiteCollection.from_points(
            LONS, LATS, req_site_params=adj.REQUIRES_SITES_PARAMETERS)
        cmaker._init_sites(sites)
        cdep = np.array([0.0, 15.0, 25.0, 40.0])
        site_depth = np.zeros(len(LATS))
        ctx = self._make_ctx(cmaker, clon=LONS, clat=LATS, cdep=cdep,
                             depth=site_depth)
        mea, _, _, _ = cmaker.get_mean_stds([ctx])
        for m, imt in enumerate(IMTS):
            path_adj = raytrace_path_adj(
                gd["raytrace_grids"]["adj_per_km"][imt],
                LONS, LATS, LONS, LATS, gd["h3_res"],
                origin_depths=cdep, site_depths=site_depth)
            expected = (DL2L_MEAN_PER_CELL[m][0]
                        + DS2S_MEAN_PER_CELL[m] + path_adj)
            aae(mea[GRID, m] - mea[BASE, m], expected, decimal=DP)

    def test_closest_rupture_with_real_rupture_geometry(self):
        # genctxs on a real dipping SimpleFaultSurface + buried
        # SiteCollection: clon/clat/cdep must match the surface's own
        # get_closest_points, their 3-D chord to each site must equal
        # the unclipped rrup, and compute() must still match
        # dL2L + dS2S + the integrated path adjustment.
        surface = SimpleFaultSurface.from_fault_data(
            fault_trace=Line([Point(0.0, -0.5), Point(0.0, 0.5)]),
            upper_seismogenic_depth=10.0,
            lower_seismogenic_depth=30.0,
            dip=60.0, mesh_spacing=1.0)
        rup = BaseRupture(mag=6.5, rake=0.0,
                          tectonic_region_type='Active Shallow Crust',
                          hypocenter=Point(0.0, 0.0, 20.0),
                          surface=surface)
        rup.rup_id = 0
        dst = self._grid_with_path_ray_origin("closest_rupture")
        gd = load_residual_grids(dst)
        base = valid.gsim(BASE_GSIM)
        adj = GridAdjustedGMPE(gmpe_name=BASE_GSIM, grid_hdf5_file=dst)
        cmaker = simple_cmaker([base, adj], IMTS)
        lons = np.array([0.1, 0.2, 0.3, 0.4])
        lats = np.array([0.0, 0.1, 0.2, 0.3])
        site_depths = np.array([0.0, 2.0, 5.0, 10.0])
        sites = SiteCollection.from_points(
            lons, lats, depths=site_depths,
            req_site_params=adj.REQUIRES_SITES_PARAMETERS)
        sites._set('vs30', 760.0)
        cmaker._init_sites(sites)
        ctx = cmaker.recarray(list(cmaker.genctxs([rup], sites, src_id=0)))
        # Pin clon/clat/cdep to the surface's own closest-point calc.
        cp = surface.get_closest_points(Mesh(lons, lats, site_depths))
        aae(ctx.clon, cp.lons)
        aae(ctx.clat, cp.lats)
        aae(ctx.cdep, cp.depths)
        # 3-D chord from closest point to site must equal unclipped rrup;
        # also catches an incorrect ctx.depth since rrup uses the real
        # site depths via the mesh.
        xyz_c = spherical_to_cartesian(ctx.clon, ctx.clat, ctx.cdep)
        xyz_s = spherical_to_cartesian(ctx.lon, ctx.lat, ctx.depth)
        aae(np.linalg.norm(xyz_c - xyz_s, axis=1), ctx.rrup)
        mea, _, _, _ = cmaker.get_mean_stds([ctx])
        for m, imt in enumerate(IMTS):
            dL2L = grid_lookup(gd["grids"][imt]["dL2L"],
                               ctx.hypo_lat, ctx.hypo_lon,
                               gd["h3_res"])["mean"]
            dS2S = grid_lookup(gd["grids"][imt]["dS2S"],
                               ctx.lat, ctx.lon, gd["h3_res"])["mean"]
            path_adj = raytrace_path_adj(
                gd["raytrace_grids"]["adj_per_km"][imt],
                ctx.clon, ctx.clat, ctx.lon, ctx.lat, gd["h3_res"],
                origin_depths=ctx.cdep, site_depths=ctx.depth)
            aae(mea[GRID, m] - mea[BASE, m],
                dL2L + dS2S + path_adj, decimal=DP)


class MeanAndSigmaAdjustmentTest(_GridAdjustedBase):
    """Central mean + sigma adjustments on the backbone output."""

    def test_mean_and_sigma(self):
        # Check expected values
        mea, sig, tau, phi = self._get_mean_stds(IMTS)
        for m in range(len(IMTS)):
            aae(mea[GRID, m] - mea[BASE, m], EXPECTED_MEAN_DIFFS[m],
                decimal=DP)
            # dL2L uses "replace" with scalar, IMT-specific sigma
            aae(tau[GRID, m],
                np.full(len(LATS), DL2L_SIG[m]), decimal=DP)
            # phi: subtract per-cell dS2S sigma (site-varying) and scalar
            # adj_per_km sigma, both IMT-specific
            aae(phi[GRID, m],
                np.sqrt(phi[BASE, m] ** 2 - DS2S_SIG_PER_CELL[m] ** 2
                        - ATT_SIG[m] ** 2), decimal=DP)
            aae(sig[GRID, m],
                np.sqrt(tau[GRID, m] ** 2 + phi[GRID, m] ** 2), decimal=DP)

    def test_sigma_actions_and_components(self):
        # Check all actions on every component, with scalar and cell values.
        # Expected variances start from sig=5, tau=3, phi=4 and adjustment=1.
        variances = {
            ("replace", "sig"): [1, 9, 16],
            ("replace", "tau"): [17, 1, 16],
            ("replace", "phi"): [10, 9, 1],
            ("add", "sig"): [26, 9, 16],
            ("add", "tau"): [26, 10, 16],
            ("add", "phi"): [26, 9, 17],
            ("sub", "sig"): [24, 9, 16],
            ("sub", "tau"): [24, 8, 16],
            ("sub", "phi"): [24, 9, 15]}
        for scalar in (True, False):
            scale = np.ones(2) if scalar else np.array([1., 2.])
            values = 1. if scalar else scale
            for (action, component), expected in variances.items():
                with self.subTest(scalar=scalar, action=action,
                                  component=component):
                    out = np.array([5., 3., 4.])[:, None] * scale
                    mod.adjust_sigma(values, {"sig_comp_modified": component},
                                     action, *out)
                    np.testing.assert_allclose(
                        out, np.sqrt(expected)[:, None] * scale)

    def test_sigma_preserves_sites_outside_grid(self):
        # Per-cell sig lookups return 0 for sites outside every H3 cell.
        # Without the `found` mask adjust_sigma would overwrite those
        # sites' sigma with 0; the mask ensures they keep their original
        # value. Covers 'replace', 'add', 'sub' and all three components.
        orig_sig, orig_tau, orig_phi = 0.7, 0.4, 0.57
        sig_vals = np.array([0.2, 0.0])
        found = np.array([True, False])
        for action in ("replace", "add", "sub"):
            for comp in ("sig", "tau", "phi"):
                with self.subTest(action=action, component=comp):
                    sig = np.full(2, orig_sig)
                    tau = np.full(2, orig_tau)
                    phi = np.full(2, orig_phi)
                    mod.adjust_sigma(
                        sig_vals, {"sig_comp_modified": comp},
                        action, sig, tau, phi, found=found)
                    # Site 1 is outside the grid: its component is untouched.
                    self.assertAlmostEqual(
                        {"sig": sig, "tau": tau, "phi": phi}[comp][1],
                        {"sig": orig_sig, "tau": orig_tau,
                         "phi": orig_phi}[comp])
                    # Scalar fallback (no found mask) still updates every site.
                    sig2 = np.full(2, orig_sig)
                    tau2 = np.full(2, orig_tau)
                    phi2 = np.full(2, orig_phi)
                    mod.adjust_sigma(
                        0.1, {"sig_comp_modified": comp},
                        action, sig2, tau2, phi2)
                    self.assertFalse(
                        np.allclose(
                            {"sig": sig2, "tau": tau2, "phi": phi2}[comp],
                            {"sig": orig_sig, "tau": orig_tau,
                             "phi": orig_phi}[comp]))

    def test_resolved_adjustments(self):
        # Check the combined mean, SE and per-cell sigma against expected
        # fixture values for every term/IMT, including integrated path SE.
        gd = load_residual_grids(GRID_HDF5)
        ctx = np.rec.fromarrays(
            [np.zeros(len(LATS)), np.zeros(len(LONS)), LATS, LONS],
            names="hypo_lat,hypo_lon,lat,lon")
        for m, imt in enumerate(IMTS):
            expected = {
                "dL2L": {
                    "mean": np.full(len(LATS), DL2L_MEAN_PER_CELL[m][0]),
                    "mean_se": np.full(len(LATS), DL2L_SE_PER_CELL[m][0])},
                "dS2S": {"mean": DS2S_MEAN_PER_CELL[m],
                         "mean_se": DS2S_SE_PER_CELL[m],
                         "sig": DS2S_SIG_PER_CELL[m]},
                "adj_per_km": {"mean": EXPECTED_PATH_ADJ[m],
                               "mean_se": EXPECTED_PATH_SE_ADJ[m]}}
            for term, values in expected.items():
                adjs = mod._resolve_adjs(
                    gd, gd["res_terms"][term], term, imt, ctx)
                # Ignore underscore-prefixed sidecar keys (e.g. _found)
                self.assertEqual(
                    {k for k in adjs if not k.startswith("_")},
                    set(values.keys()))
                for key, value in values.items():
                    aae(adjs[key], value, decimal=DP)

    def test_no_adjustment_for_missing_imt(self):
        # Check that no adjustment is applied to IMT without adjustments
        mea, sig, _, _ = self._get_mean_stds(["SA(3.0)"])
        aae(mea[BASE], mea[GRID])
        aae(sig[BASE], sig[GRID])

    def test_error_non_random_effects_base_gsim(self):
        # Check that cannot use specified adjs for tau/phi with non-random
        # effects GMM
        with self.assertRaises(ValueError):
            GridAdjustedGMPE(
                gmpe_name="Campbell2003", grid_hdf5_file=GRID_HDF5)


class EpsilonsTest(_GridAdjustedBase):
    """Per-term epsilon shifts on branch means and their validation."""

    def test_epsilons_shift_mean_by_eps_times_se(self):
        # Non-zero epsilon must shift the mean by epsilon * mean_se for
        # each term. Hypo is at origin so dL2L always picks cell 0;
        # dS2S and dP2P use per-site/per-path SE values from the HDF5
        for eps in [-1.732, 1.0, 1.732]:
            eps_dict = {"dL2L": eps, "dS2S": eps, "adj_per_km": eps}
            mea, *_ = self._get_mean_stds(IMTS, epsilons=eps_dict)
            mea_cen, *_ = self._get_mean_stds(IMTS)
            for m in range(len(IMTS)):
                expected_shift = eps * (
                    DL2L_SE_PER_CELL[m][0]
                    + DS2S_SE_PER_CELL[m]
                    + EXPECTED_PATH_SE_ADJ[m])
                aae(mea[GRID, m] - mea_cen[GRID, m], expected_shift,
                    decimal=DP)

    def test_epsilons_missing_se_raises(self):
        # Non-zero epsilon for a term whose mean_se dataset is absent
        # must raise rather than silently falling back to the central
        with tempfile.TemporaryDirectory() as td:
            stripped = os.path.join(td, "no_se.hdf5")
            shutil.copy(GRID_HDF5, stripped)
            with h5py.File(stripped, "a") as hf:
                for term in ("dL2L", "dS2S", "adj_per_km"):
                    for imt_str in hf[term]:
                        key = f"{term}_mean_se"
                        if key in hf[term][imt_str]:
                            del hf[term][imt_str][key]
            base = valid.gsim(BASE_GSIM)
            central = GridAdjustedGMPE(
                gmpe_name=BASE_GSIM, grid_hdf5_file=stripped)
            central_cm = simple_cmaker([base, central], IMTS)
            out = central_cm.get_mean_stds([self._make_ctx(central_cm)])
            aae(out, self._get_mean_stds(IMTS))
            adj = GridAdjustedGMPE(gmpe_name=BASE_GSIM,
                                   grid_hdf5_file=stripped,
                                   epsilons={"dL2L": 1.0})
            cmaker = simple_cmaker([base, adj], ["PGA"])
            with self.assertRaises(ValueError):
                cmaker.get_mean_stds([self._make_ctx(cmaker)])

    def test_epsilons_unknown_term_raises(self):
        # Unknown term names must raise rather than silently default
        with self.assertRaises(ValueError):
            GridAdjustedGMPE(gmpe_name=BASE_GSIM, grid_hdf5_file=GRID_HDF5,
                             epsilons={"dL2L": 1.0, "nope": 0.5})


class PathCapTest(_GridAdjustedBase):
    """Per-ray path cap applied to the summed central + eps*SE total."""

    def test_path_cap_clips_per_branch_total(self):
        # Per-branch cap bounds (central + eps*SE) on path. Covers both
        # the eps=0 central-only case and the eps!=0 branch case
        cap = 0.5
        for eps in (0.0, 1.732):
            eps_dict = {"dL2L": 0.0, "dS2S": 0.0, "adj_per_km": eps}
            mea, *_ = self._get_mean_stds(
                IMTS, epsilons=eps_dict, path_cap=cap)
            base_mea, *_ = self._get_mean_stds(IMTS)
            for m in range(len(IMTS)):
                capped_total = np.clip(
                    EXPECTED_PATH_ADJ[m] + eps * EXPECTED_PATH_SE_ADJ[m],
                    -cap, cap)
                expected_diff = (DL2L_MEAN_PER_CELL[m][0]
                                 + DS2S_MEAN_PER_CELL[m] + capped_total)
                aae(mea[GRID, m] - base_mea[BASE, m], expected_diff,
                    decimal=DP)

    def test_path_cap_is_a_noop_when_non_binding(self):
        # An empty cap or a cap above the largest uncapped total must leave
        # the mean identical to the uncapped run
        eps_dict = {"dL2L": 0.0, "dS2S": 0.0, "adj_per_km": 1.732}
        mea_ref, *_ = self._get_mean_stds(IMTS, epsilons=eps_dict)
        for cap in ('', 10.0):
            mea, *_ = self._get_mean_stds(
                IMTS, epsilons=eps_dict, path_cap=cap)
            # A numeric cap takes a different arithmetic path (adds
            # capped_total - mean_adj) so rounding differs at ~1e-16
            np.testing.assert_array_almost_equal(mea, mea_ref, decimal=14)

    def test_path_cap_differs_across_cap_values(self):
        # Different caps on the same ctx share the central part but still
        # produce distinct means (clip is applied in apply_epsilons)
        base = valid.gsim(BASE_GSIM)
        tight = GridAdjustedGMPE(gmpe_name=BASE_GSIM,
                                 grid_hdf5_file=GRID_HDF5, path_cap=0.5)
        loose = GridAdjustedGMPE(gmpe_name=BASE_GSIM,
                                 grid_hdf5_file=GRID_HDF5, path_cap=10.0)
        self.assertEqual(tight.central_key, loose.central_key)
        cmaker = simple_cmaker([base, tight, loose], IMTS)
        out = cmaker.get_mean_stds([self._make_ctx(cmaker)])
        # Different caps must produce different mean predictions
        self.assertFalse(np.array_equal(out[0, 1], out[0, 2]))


class GridLoaderAndSharingTest(_GridAdjustedBase):
    """File loading, logic-tree round trips, pickling, grid sharing,
    and wrapping by ModifiableGMPE."""

    def test_pathlib_grid_file(self):
        # A pathlib filename must give the same results as a string
        # filename (sanity check for usage outside of engine calcs)
        adj = GridAdjustedGMPE(gmpe_name=BASE_GSIM,
                               grid_hdf5_file=Path(GRID_HDF5))
        self.assertEqual(adj.kwargs['grid_hdf5_file'], GRID_HDF5)
        cmaker = simple_cmaker([valid.gsim(BASE_GSIM), adj], IMTS)
        out = cmaker.get_mean_stds([self._make_ctx(cmaker)])
        aae(out, self._get_mean_stds(IMTS))

    def test_grid_subdirectories_survive_logic_tree_round_trip(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for name in ('low', 'high'):
                folder = root / name
                folder.mkdir()
                shutil.copy(GRID_HDF5, folder / 'adjustments.hdf5')
            with h5py.File(root / 'high/adjustments.hdf5', 'a') as hf:
                hf['dL2L']['PGA']['dL2L'][:] += 0.5
            branches = ''.join(f'''
              <logicTreeBranch branchID="{name}">
                <uncertaintyModel>
                  [GridAdjustedGMPE]
                  gmpe_name = "{BASE_GSIM}"
                  grid_hdf5_file = "{name}/adjustments.hdf5"
                </uncertaintyModel>
                <uncertaintyWeight>0.5</uncertaintyWeight>
              </logicTreeBranch>''' for name in ('low', 'high'))
            xml = root / 'gsim.xml'
            xml.write_text(f'''
            <nrml xmlns="http://openquake.org/xmlns/nrml/0.5">
            <logicTree logicTreeID="lt">
              <logicTreeBranchSet
                  uncertaintyType="gmpeModel" branchSetID="bs"
                  applyToTectonicRegionType="Active Shallow Crust">
                {branches}
              </logicTreeBranchSet>
            </logicTree>
            </nrml>''')
            tree = GsimLogicTree(str(xml), ['*'])
            with hdf5.File(root / 'tree.hdf5', 'w') as ds:
                ds['tree'] = tree
            with hdf5.File(root / 'tree.hdf5', 'r') as ds:
                restored = ds['tree']
        gsims = [b.gsim for b in restored.branches]
        for name, gsim in zip(('low', 'high'), gsims, strict=True):
            self.assertIn(f'"{name}/adjustments.hdf5"', gsim._toml)
        cmaker = simple_cmaker(gsims, ['PGA'])
        mean = cmaker.get_mean_stds([self._make_ctx(cmaker)])[0]
        aae(mean[1] - mean[0], 0.5)

    def test_grids_shared_and_pickled(self):
        # Like GMPETable, pickling preserves the loaded grids and their
        # sharing, even after the extracted HDF5 file has been deleted.
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, 'adjustments.hdf5')
            shutil.copy(GRID_HDF5, path)
            gsims = [GridAdjustedGMPE(gmpe_name=BASE_GSIM,
                                      grid_hdf5_file=path,
                                      epsilons={"dL2L": eps})
                     for eps in (-1., 1.)]
            self.assertIs(gsims[0].grid_data, gsims[1].grid_data)
            data = pickle.dumps(gsims)
        with mock.patch.object(mod, 'get_residual_grids',
                               side_effect=AssertionError('Reopened grids')):
            restored = pickle.loads(data)
        self.assertIs(restored[0].grid_data, restored[1].grid_data)
        new = restored[1]
        self.assertEqual(new.central_key, gsims[1].central_key)
        cmaker = simple_cmaker([valid.gsim(BASE_GSIM), gsims[1]], IMTS)
        ctx = self._make_ctx(cmaker)
        expected = cmaker.get_mean_stds([ctx])
        cmaker = simple_cmaker([valid.gsim(BASE_GSIM), new], IMTS)
        np.testing.assert_array_equal(
            cmaker.get_mean_stds([self._make_ctx(cmaker)]), expected)

    @skipIf(sys.platform == 'win32', 'the cache is not working(?)')
    def test_grid_replacement(self):
        # A new instance must use the updated HDF5 at the same path, while
        # the original instance retains its loaded grid
        with tempfile.TemporaryDirectory() as td:
            grid_path = os.path.join(td, "adjustments.hdf5")
            shutil.copy(GRID_HDF5, grid_path)
            kwargs = dict(gmpe_name=BASE_GSIM, grid_hdf5_file=grid_path)
            first = GridAdjustedGMPE(**kwargs)
            cmaker = simple_cmaker([first], ["PGA"])
            ctx = cmaker.recarray([self._make_ctx(cmaker)])

            def _compute(gsim):
                out = np.zeros((4, len(cmaker.imts), len(ctx)))
                gsim.compute(ctx, cmaker.imts, *out)
                return out

            before = _compute(first)
            with h5py.File(grid_path, "a") as hf:
                dataset = hf["dL2L"]["PGA"]["dL2L"]
                dataset[:] = dataset[:] + 0.5
            after = _compute(GridAdjustedGMPE(**kwargs))
            aae(after[0] - before[0], 0.5)
            np.testing.assert_array_equal(after[1:], before[1:])
            np.testing.assert_array_equal(_compute(first), before)

    def test_shared_vs_separate_equivalence(self):
        # Shared (27 adj GSIMs in one cmaker, central part computed once)
        # must match separate (each adj in its own cmaker) across all 27
        # epsilon combos
        levels = [-1.732, 0.0, 1.732]
        combos = [{"dL2L": a, "dS2S": b, "adj_per_km": c}
                  for a in levels for b in levels for c in levels]

        base = valid.gsim(BASE_GSIM)
        reference = []
        for eps in combos:
            adj = GridAdjustedGMPE(gmpe_name=BASE_GSIM,
                                   grid_hdf5_file=GRID_HDF5, epsilons=eps)
            cm = simple_cmaker([base, adj], IMTS)
            ctx = cm.recarray([self._make_ctx(cm)])
            reference.append(cm.get_mean_stds([ctx, ctx], split_by_mag=False))

        adjs = [GridAdjustedGMPE(gmpe_name=BASE_GSIM,
                                 grid_hdf5_file=GRID_HDF5, epsilons=eps)
                for eps in combos]
        cm = simple_cmaker(adjs[:1] + [base] + adjs[1:], IMTS)
        ctx = cm.recarray([self._make_ctx(cm)])
        with mock.patch.object(mod, '_raytrace_path_adjs',
                               wraps=mod._raytrace_path_adjs) as raytrace:
            shared = cm.get_mean_stds([ctx, ctx], split_by_mag=False)
        # All 27 branches share one ray trace per IMT and slice.
        self.assertEqual(raytrace.call_count, 2 * len(IMTS))
        np.testing.assert_array_equal(shared[:, 1], reference[0][:, 0])
        for i, eps in enumerate(combos):
            g = i + (i > 0)
            for name_i, name in enumerate(("mean", "sig", "tau", "phi")):
                np.testing.assert_array_equal(
                    reference[i][name_i, 1], shared[name_i, g],
                    err_msg=f"{name} mismatch for epsilons={eps}")

    def test_sharing_preserves_backbone_adjustment_order(self):
        # Sharing must preserve the effect of backbone adjustment order
        steps = [("add_between_within_stds", {"with_betw_ratio": 1.0}),
                 ("set_between_epsilon", {"epsilon_tau": 1.0})]
        gsims = [GridAdjustedGMPE(
            gmpe_name="ModifiableGMPE", grid_hdf5_file=GRID_HDF5,
            gmpe={BASE_GSIM: {}}, **dict(order))
            for order in (steps, steps[::-1])]
        separate = []
        for gsim in gsims:
            cmaker = simple_cmaker([gsim], ["PGA"])
            out = cmaker.get_mean_stds([self._make_ctx(cmaker)])
            separate.append(out[:, 0])
        self.assertFalse(np.array_equal(separate[0][0], separate[1][0]))
        cmaker = simple_cmaker(gsims, ["PGA"])
        shared = cmaker.get_mean_stds([self._make_ctx(cmaker)])
        for i, expected in enumerate(separate):
            np.testing.assert_array_equal(shared[:, i], expected)

    def test_wrapped_in_modifiable_gmpe(self):
        # A GridAdjustedGMPE wrapped by ModifiableGMPE is computed via its
        # compute method and must give the same results
        wrapper = ModifiableGMPE(gmpe={"GridAdjustedGMPE": {
            "gmpe_name": BASE_GSIM, "grid_hdf5_file": GRID_HDF5}})
        base = valid.gsim(BASE_GSIM)
        cmaker = simple_cmaker([base, wrapper], IMTS)
        out = cmaker.get_mean_stds([self._make_ctx(cmaker)])
        aae(out, self._get_mean_stds(IMTS))


class GridAdjustedGMPERealizationTest(unittest.TestCase):
    """
    Tests for the realization_index kwarg of GridAdjustedGMPE.

    The multi-realization HDF5 layout is the same as the standard one plus
    a 2D dataset ``{term}_realizations`` of shape (n_cells, N) per IMT; the
    kwarg selects the r-th column as the mean grid.
    """

    N_REALIZATIONS = 3
    IMTS = ["PGA"]
    LATS = np.array([0.0, 10.0, 20.0, 40.0])
    LONS = np.array([0.0, 10.0, 20.0, 40.0])

    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp()
        self.rlz_hdf5 = os.path.join(self.tmp_dir, "realizations.hdf5")
        self.central_mean = np.array([0.10, 0.20, 0.30, 0.40])
        # Each column is central +/- a known delta so the per-column shift
        # at each (lat, lon) cell is predictable
        self.realizations = np.array([
            self.central_mean - 0.05,  # r=0
            self.central_mean,         # r=1 (equals central)
            self.central_mean + 0.05,  # r=2
        ]).T  # shape (4, 3)
        self._write_fixture(self.rlz_hdf5, with_realizations=True)
        # A central-mean-only file (no realizations stack) so the
        # request-but-missing path can be exercised
        self.no_rlz_hdf5 = os.path.join(self.tmp_dir, "no_rlz.hdf5")
        self._write_fixture(self.no_rlz_hdf5, with_realizations=False)
        # Clear cache so each test starts from a cold load
        mod._GRID_CACHE.clear()

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)
        mod._GRID_CACHE.clear()

    def _write_fixture(self, path, *, with_realizations):
        cells = [mod.h3.latlng_to_cell(float(lat), float(lon), 2)
                 for lat, lon in zip(self.LATS, self.LONS)]
        lats = np.array([mod.h3.cell_to_latlng(c)[0] for c in cells])
        lons = np.array([mod.h3.cell_to_latlng(c)[1] for c in cells])
        with h5py.File(path, "w") as hf:
            hf.attrs["res_terms"] = json.dumps({
                "dL2L": {"location": "hypo", "sig_adjustment": "none"},
            })
            grp = hf.create_group("dL2L")
            for imt in self.IMTS:
                g = grp.create_group(imt)
                g.create_dataset("cell_id", data=np.array(cells, dtype="S"))
                g.create_dataset("cell_lat", data=lats)
                g.create_dataset("cell_lon", data=lons)
                g.create_dataset("dL2L",
                                  data=self.central_mean.astype(np.float32))
                if with_realizations:
                    g.create_dataset(
                        "dL2L_realizations",
                        data=self.realizations.astype(np.float32))

    def _make_ctx(self, cmaker):
        defaults = dict(mag=6.0, rake=0.0, hypo_depth=10.0, vs30=760.0,
                        rrup=np.array([10.0, 20.0, 30.0, 50.0]),
                        rjb=np.array([10.0, 20.0, 30.0, 50.0]),
                        lat=self.LATS, lon=self.LONS,
                        hypo_lat=0.0, hypo_lon=0.0)
        ctx = cmaker.new_ctx(len(self.LATS))
        for k, v in defaults.items():
            setattr(ctx, k, v)
        return ctx

    def test_default_uses_central(self):
        # realization_index='' selects the 1D <term> central mean
        gd = load_residual_grids(self.rlz_hdf5)
        cells = [mod.h3.latlng_to_cell(float(lat), float(lon), 2)
                 for lat, lon in zip(self.LATS, self.LONS)]
        for cell, expected in zip(cells, self.central_mean):
            self.assertAlmostEqual(
                gd["grids"]["PGA"]["dL2L"]["mean"][cell], expected, places=6)

    def test_realization_index_selects_rth_column(self):
        # Each integer index must select the matching realization column
        cells = [mod.h3.latlng_to_cell(float(lat), float(lon), 2)
                 for lat, lon in zip(self.LATS, self.LONS)]
        for r in range(self.N_REALIZATIONS):
            gd = load_residual_grids(self.rlz_hdf5, realization_index=r)
            for cell, expected in zip(cells, self.realizations[:, r]):
                self.assertAlmostEqual(
                    gd["grids"]["PGA"]["dL2L"]["mean"][cell], expected,
                    places=6)

    def test_realization_index_out_of_range_raises(self):
        with self.assertRaises(ValueError) as cm:
            load_residual_grids(self.rlz_hdf5, realization_index=99)
        self.assertIn("out of range", str(cm.exception))

    def test_realization_index_requires_stack(self):
        # An HDF5 without <term>_realizations must raise when the caller
        # asks for a realization column (no silent fallback to central)
        with self.assertRaises(ValueError) as cm:
            load_residual_grids(self.no_rlz_hdf5, realization_index=0)
        self.assertIn("dL2L_realizations", str(cm.exception))

    def test_cache_key_includes_realization_index(self):
        # Distinct realization_index values produce distinct cached entries;
        # repeating one value hits the cache (same object returned)
        gd_central = mod.get_residual_grids(self.rlz_hdf5)
        gd_r0 = mod.get_residual_grids(self.rlz_hdf5, realization_index=0)
        gd_r1 = mod.get_residual_grids(self.rlz_hdf5, realization_index=1)
        self.assertIs(mod.get_residual_grids(self.rlz_hdf5), gd_central)
        self.assertIsNot(gd_central, gd_r0)
        self.assertIsNot(gd_r0, gd_r1)

    def test_gsim_constructor_normalises_realization_index(self):
        # Empty string (from gmmLT XML) and None (from Python) both mean
        # "central"; an int is stored as-is
        central = GridAdjustedGMPE(
            gmpe_name=BASE_GSIM, grid_hdf5_file=self.rlz_hdf5)
        self.assertIsNone(central.realization_index)
        branch = GridAdjustedGMPE(
            gmpe_name=BASE_GSIM, grid_hdf5_file=self.rlz_hdf5,
            realization_index=2)
        self.assertEqual(branch.realization_index, 2)

    def test_realization_mean_shift_matches_column(self):
        # The end-to-end mean shift vs. the backbone must equal the r-th
        # column's cell value (hypo at origin picks cell 0 for all rows,
        # so the shift is constant across the context)
        base = valid.gsim(BASE_GSIM)
        for r in range(self.N_REALIZATIONS):
            adj = GridAdjustedGMPE(
                gmpe_name=BASE_GSIM, grid_hdf5_file=self.rlz_hdf5,
                realization_index=r)
            cmaker = simple_cmaker([base, adj], self.IMTS)
            mea = cmaker.get_mean_stds([self._make_ctx(cmaker)])[0]
            expected_shift = self.realizations[0, r]  # hypo at cell 0
            aae(mea[GRID, 0] - mea[BASE, 0],
                np.full(len(self.LATS), expected_shift), decimal=DP)


class GridAdjustedGMPEJointPosteriorTest(unittest.TestCase):
    """
    End-to-end check that each realization_index branch applies a coherent
    joint shift across all three location types (hypo, site, path) and
    preserves aleatory sigma across realizations.
    """

    N_REALIZATIONS = 3
    IMTS = ["PGA", "SA(0.5)"]
    LATS = np.array([0.0, 10.0, 20.0, 40.0])
    LONS = np.array([0.0, 10.0, 20.0, 40.0])

    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp()
        self.hdf5 = os.path.join(self.tmp_dir, "joint.hdf5")
        self._write_fixture()
        mod._GRID_CACHE.clear()

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)
        mod._GRID_CACHE.clear()

    def _write_fixture(self):
        # Three terms matching the production test file: dL2L (hypo),
        # dS2S (site, per-cell phi sub), adj_per_km (path, scalar phi sub).
        # Each column holds non-symmetric per-term/IMT/cell values so the
        # branch mean shift is a distinct joint draw rather than +/- k * SE.
        rng = np.random.default_rng(0)
        n_rlz = self.N_REALIZATIONS
        term_locs = [("dL2L", "hypo", "replace", "tau"),
                     ("dS2S", "site", "sub", "phi"),
                     ("adj_per_km", "path", "sub", "phi")]
        with h5py.File(self.hdf5, "w") as hf:
            hf.attrs["res_terms"] = json.dumps({
                t: {"location": loc, "sig_adjustment": act,
                    "sig_comp_modified": comp}
                for t, loc, act, comp in term_locs})
            for term, location, action, _comp in term_locs:
                grp = hf.create_group(term)
                for imt in self.IMTS:
                    # Build cells per term; keep hypo-term and site-term
                    # grids on the same cells so lookups are predictable
                    cells = [mod.h3.latlng_to_cell(
                                float(lat), float(lon), 2)
                             for lat, lon in zip(self.LATS, self.LONS)]
                    # Dedup, keep first-occurrence ordering so cell 0 = hypo
                    uniq = list(dict.fromkeys(cells))
                    lats = np.array([mod.h3.cell_to_latlng(c)[0]
                                     for c in uniq])
                    lons = np.array([mod.h3.cell_to_latlng(c)[1]
                                     for c in uniq])
                    central = rng.normal(0.0, 0.1, len(uniq)).astype(
                        np.float32)
                    # Non-symmetric realizations: distinct deltas per column
                    realizations = (central[:, None]
                                    + rng.normal(0.0, 0.05,
                                                 (len(uniq), n_rlz))
                                    ).astype(np.float32)
                    g = grp.create_group(imt)
                    g.create_dataset("cell_id",
                                     data=np.array(uniq, dtype="S"))
                    g.create_dataset("cell_lat", data=lats)
                    g.create_dataset("cell_lon", data=lons)
                    g.create_dataset(term, data=central)
                    g.create_dataset(f"{term}_realizations",
                                     data=realizations)
                    # Sigma: scalar for dL2L/adj_per_km, per-cell for dS2S.
                    # Values are identical across realizations by design.
                    if term == "dS2S":
                        g.create_dataset(
                            f"{term}_sig",
                            data=np.full(len(uniq), 0.05, np.float32))
                    else:
                        g.attrs[f"{term}_sig"] = 0.05

    def _make_ctx(self, cmaker):
        defaults = dict(mag=6.0, rake=0.0, hypo_depth=10.0, vs30=760.0,
                        rrup=np.array([10.0, 20.0, 30.0, 50.0]),
                        rjb=np.array([10.0, 20.0, 30.0, 50.0]),
                        lat=self.LATS, lon=self.LONS,
                        hypo_lat=0.0, hypo_lon=0.0)
        ctx = cmaker.new_ctx(len(self.LATS))
        for k, v in defaults.items():
            setattr(ctx, k, v)
        return ctx

    def test_joint_shift_matches_per_term_lookup(self):
        # The end-to-end mean shift per branch must equal the sum of the
        # three independent term lookups (hypo + site + path) at the same
        # realization_index. All branches evaluated in one ContextMaker to
        # exercise the engine's central-computation grouping.
        base = valid.gsim(BASE_GSIM)
        gsims = [GridAdjustedGMPE(
                    gmpe_name=BASE_GSIM, grid_hdf5_file=self.hdf5,
                    realization_index=r)
                 for r in range(self.N_REALIZATIONS)]
        cmaker = simple_cmaker([base, *gsims], self.IMTS)
        ctx = self._make_ctx(cmaker)
        mea, sig, tau, phi = cmaker.get_mean_stds([ctx])
        for r in range(self.N_REALIZATIONS):
            gd = load_residual_grids(self.hdf5, realization_index=r)
            hypo_lat = np.full(len(self.LATS), 0.0)
            hypo_lon = np.full(len(self.LONS), 0.0)
            for m, imt in enumerate(self.IMTS):
                dL = grid_lookup(gd["grids"][imt]["dL2L"],
                                 hypo_lat, hypo_lon, gd["h3_res"])["mean"]
                dS = grid_lookup(gd["grids"][imt]["dS2S"],
                                 self.LATS, self.LONS,
                                 gd["h3_res"])["mean"]
                dP = raytrace_path_adj(
                    gd["raytrace_grids"]["adj_per_km"][imt],
                    hypo_lon, hypo_lat, self.LONS, self.LATS, gd["h3_res"])
                expected = dL + dS + dP
                observed = mea[1 + r, m] - mea[0, m]
                aae(observed, expected, decimal=DP)

    def test_aleatory_invariance_across_realizations(self):
        # Sigma config (and the <term>_sig datasets) does not depend on
        # realization_index, so sig/tau/phi must be byte-identical across
        # all three branches.
        gsims = [GridAdjustedGMPE(
                    gmpe_name=BASE_GSIM, grid_hdf5_file=self.hdf5,
                    realization_index=r)
                 for r in range(self.N_REALIZATIONS)]
        cmaker = simple_cmaker(gsims, self.IMTS)
        ctx = self._make_ctx(cmaker)
        _, sig, tau, phi = cmaker.get_mean_stds([ctx])
        for r in range(1, self.N_REALIZATIONS):
            np.testing.assert_array_equal(sig[r], sig[0])
            np.testing.assert_array_equal(tau[r], tau[0])
            np.testing.assert_array_equal(phi[r], phi[0])

    def test_double_count_rlz_plus_nonzero_epsilon_raises(self):
        # realization_index + non-zero epsilon mixes two propagation modes
        # and is rejected at GSIM construction.
        with self.assertRaises(ValueError) as cm:
            GridAdjustedGMPE(
                gmpe_name=BASE_GSIM, grid_hdf5_file=self.hdf5,
                realization_index=0,
                epsilons={"dL2L": 1.0})
        self.assertIn("cannot be combined", str(cm.exception))

    def test_zero_epsilons_do_not_trigger_double_count(self):
        # A fully-zero epsilons dict is the default case and must remain
        # compatible with any realization_index
        GridAdjustedGMPE(
            gmpe_name=BASE_GSIM, grid_hdf5_file=self.hdf5,
            realization_index=0,
            epsilons={"dL2L": 0.0, "dS2S": 0.0, "adj_per_km": 0.0})

    def test_realization_index_rejects_float(self):
        with self.assertRaises(TypeError):
            GridAdjustedGMPE(
                gmpe_name=BASE_GSIM, grid_hdf5_file=self.hdf5,
                realization_index=1.5)

    def test_realization_index_rejects_bool(self):
        with self.assertRaises(TypeError):
            GridAdjustedGMPE(
                gmpe_name=BASE_GSIM, grid_hdf5_file=self.hdf5,
                realization_index=True)

    def test_loader_entry_points_reject_non_int(self):
        # Direct callers of load_residual_grids / get_residual_grids must
        # see the same TypeError as the GSIM constructor so a float or
        # Boolean cannot silently truncate to a valid column index.
        for bad in (1.5, -0.5, True, "1"):
            with self.assertRaises(TypeError):
                load_residual_grids(self.hdf5, realization_index=bad)
            with self.assertRaises(TypeError):
                mod.get_residual_grids(self.hdf5, realization_index=bad)

    def test_dimensionality_validation(self):
        # Rewrite one realizations dataset as 1D; load must raise and
        # name the offending term, IMT and file path
        with h5py.File(self.hdf5, "a") as hf:
            del hf["dL2L"]["PGA"]["dL2L_realizations"]
            hf["dL2L"]["PGA"].create_dataset(
                "dL2L_realizations", data=np.zeros(3, np.float32))
        mod._GRID_CACHE.clear()
        with self.assertRaises(ValueError) as cm:
            load_residual_grids(self.hdf5, realization_index=0)
        msg = str(cm.exception)
        self.assertIn("ndim=1", msg)
        self.assertIn("dL2L", msg)
        self.assertIn("PGA", msg)

    def test_column_count_consistency_validation(self):
        # Every <term>_realizations in the file must declare the same
        # second dimension; a mismatched term/IMT must raise
        with h5py.File(self.hdf5, "a") as hf:
            grp = hf["dS2S"]["PGA"]
            n_cells = grp["cell_id"][:].shape[0]
            del grp["dS2S_realizations"]
            grp.create_dataset(
                "dS2S_realizations",
                data=np.zeros((n_cells, self.N_REALIZATIONS + 1),
                              np.float32))
        mod._GRID_CACHE.clear()
        with self.assertRaises(ValueError) as cm:
            load_residual_grids(self.hdf5, realization_index=0)
        self.assertIn("single column count", str(cm.exception))

    def test_invalid_index_raises_cold_and_warm_cache(self):
        # A cold cache miss and a subsequent hit on a cached valid entry
        # must both raise on an out-of-range realization_index, so the
        # cache can never serve a malformed branch.
        mod._GRID_CACHE.clear()
        with self.assertRaises(ValueError):
            mod.get_residual_grids(self.hdf5, realization_index=99)  # cold
        mod.get_residual_grids(self.hdf5, realization_index=0)  # warm cache
        with self.assertRaises(ValueError):
            mod.get_residual_grids(self.hdf5, realization_index=99)  # warm

    def test_row_count_validation(self):
        # If the realizations stack has a different number of rows than
        # the cell_id dataset, load must raise
        with h5py.File(self.hdf5, "a") as hf:
            grp = hf["dS2S"]["SA(0.5)"]
            n_cells = len(grp["cell_id"][:])
            del grp["dS2S_realizations"]
            grp.create_dataset(
                "dS2S_realizations",
                data=np.zeros((n_cells + 1, self.N_REALIZATIONS),
                              np.float32))
        mod._GRID_CACHE.clear()
        with self.assertRaises(ValueError) as cm:
            load_residual_grids(self.hdf5, realization_index=0)
        self.assertIn("rows", str(cm.exception))


class ShortPeriodBoundsTest(unittest.TestCase):
    """Config validation, helper behaviour, and end-to-end compute for
    the ``short_period_floor`` and ``short_period_cap`` arguments of
    :class:`GridAdjustedGMPE`.
    """

    def _make(self, floor='', cap=''):
        return GridAdjustedGMPE(
            gmpe_name=BASE_GSIM, grid_hdf5_file=GRID_HDF5,
            short_period_floor=floor, short_period_cap=cap)

    def test_disabled_and_enabled_configs(self):
        self.assertEqual(self._make('').short_period_floor,
                         ('off', '', 0.0))
        for form in (('PGA', 0.1), ['PGA', 0.1]):
            self.assertEqual(self._make(form).short_period_floor,
                             ('anchor', 'PGA', 0.1))

    def test_wrong_shape_rejected(self):
        # Tuple form: must be two items of the right types
        for bad in (('PGA',), ('PGA', 0.1, 'extra')):
            with self.assertRaisesRegex(ValueError, "must be '' or"):
                self._make(bad)
        # Scalar / string / dict forms: caught by the floor parser
        for bad in ('PGA', {'anchor': 'PGA'}):
            with self.assertRaisesRegex(ValueError, "short_period_floor"):
                self._make(bad)

    def test_nonpositive_max_T_rejected(self):
        for bad in (0.0, -0.1):
            with self.assertRaisesRegex(ValueError, "max_T must be positive"):
                self._make(('PGA', bad))

    def test_anchor_period_above_max_T_rejected(self):
        with self.assertRaisesRegex(ValueError, "above max_T"):
            self._make(('SA(0.2)', 0.1))

    def test_helper_floors_only_short_periods(self):
        imts = [PGA(), SA(0.05), SA(0.2)]
        mean = np.array([[0.5, 0.5],
                         [0.3, 0.6],   # SA(0.05) below PGA on site 0
                         [0.1, 0.2]])  # SA(0.2) below PGA but outside window
        mod._apply_short_period_bound(mean, imts, ('PGA', 0.1),
                                       np.maximum, "short_period_floor")
        aae(mean[0], [0.5, 0.5])          # PGA unchanged
        aae(mean[1], [0.5, 0.6])          # SA(0.05) floored up on site 0
        aae(mean[2], [0.1, 0.2])          # SA(0.2) unchanged

    def test_helper_caps_only_short_periods(self):
        imts = [SA(0.01), SA(0.05), SA(0.1), SA(0.2)]
        mean = np.array([[0.9, 0.5],   # SA(0.01) above SA(0.1) on site 0
                         [0.3, 0.8],   # SA(0.05) below SA(0.1) on site 0
                         [0.6, 0.6],   # anchor
                         [0.9, 0.9]])  # SA(0.2) above SA(0.1) but outside window
        mod._apply_short_period_bound(mean, imts, ('SA(0.1)', 0.1),
                                       np.minimum, "short_period_cap")
        aae(mean[0], [0.6, 0.5])          # SA(0.01) capped on site 0
        aae(mean[1], [0.3, 0.6])          # SA(0.05) capped on site 1
        aae(mean[2], [0.6, 0.6])          # anchor unchanged
        aae(mean[3], [0.9, 0.9])          # SA(0.2) unchanged

    def test_helper_raises_when_anchor_absent(self):
        with self.assertRaisesRegex(ValueError, "PGA.*not in"):
            mod._apply_short_period_bound(
                np.zeros((2, 1)), [SA(0.05), SA(0.2)], ('PGA', 0.1),
                np.maximum, "short_period_floor")

    def test_end_to_end_bounds_short_periods_only(self):
        # With max_T spanning every IMT, each short-period cell must
        # come back at or above the matching PGA cell. The on-mean must
        # equal max(off-mean, off-PGA) element-wise.
        imts = IMTS
        base = valid.gsim(BASE_GSIM)
        off = self._make('')
        floored = self._make(floor=('PGA', 10.0))
        capped = self._make(cap=('SA(1.0)', 10.0))
        cmaker = simple_cmaker([base, off, floored, capped], imts)
        ctx = cmaker.new_ctx(len(LATS))
        for k, v in dict(mag=6.0, rake=0.0, hypo_depth=10.0, vs30=760.0,
                         rrup=np.array([10.0, 20.0, 30.0, 50.0]),
                         rjb=np.array([10.0, 20.0, 30.0, 50.0]),
                         lat=LATS, lon=LONS,
                         hypo_lat=0.0, hypo_lon=0.0).items():
            setattr(ctx, k, v)
        out = cmaker.get_mean_stds([ctx])
        mean_off, mean_floored, mean_capped = out[0, 1], out[0, 2], out[0, 3]
        cap_idx = imts.index("SA(1.0)")
        for m in range(len(imts)):
            if m != 0:
                aae(np.maximum(mean_off[m], mean_off[0]), mean_floored[m])
            if m != cap_idx:
                aae(np.minimum(mean_off[m], mean_off[cap_idx]),
                    mean_capped[m])


class ShortPeriodFloorMonotoneTest(unittest.TestCase):
    """
    Monotone-mode floor driven by a bare ``float`` passed to
    ``short_period_floor``. Validates both the parsed config and the
    running-max helper's behaviour.
    """

    def _make(self, floor=''):
        return GridAdjustedGMPE(
            gmpe_name=BASE_GSIM, grid_hdf5_file=GRID_HDF5,
            short_period_floor=floor)

    def test_disabled_and_enabled_configs(self):
        self.assertEqual(self._make('').short_period_floor,
                         ('off', '', 0.0))
        self.assertEqual(self._make(0.1).short_period_floor,
                         ('monotone', '', 0.1))
        self.assertEqual(self._make(1).short_period_floor,
                         ('monotone', '', 1.0))

    def test_nonpositive_rejected(self):
        for bad in (0.0, -0.1):
            with self.assertRaisesRegex(ValueError, "positive, finite"):
                self._make(bad)

    def test_bool_rejected(self):
        # bool is int-like in Python; must be rejected explicitly so
        # ``True`` is never silently read as ``max_T = 1.0``.
        for bad in (True, False):
            with self.assertRaisesRegex(ValueError, "cannot be a bool"):
                self._make(bad)

    def test_nonfinite_rejected(self):
        # NaN / inf are blocked by the GSIM literal validator long
        # before the constructor runs, so test the parser directly.
        for bad in (float('nan'), float('inf')):
            with self.assertRaisesRegex(ValueError, "positive, finite"):
                mod._parse_short_period_floor(bad)

    def test_unknown_types_rejected(self):
        for bad in ('0.1', {'anchor': 'PGA'}):
            with self.assertRaisesRegex(ValueError, "short_period_floor"):
                self._make(bad)

    def test_helper_running_max_over_short_periods(self):
        # PGA sits at T=0 in the ordering. Values below the running max
        # get lifted up to the preceding period's value; values above
        # pass through and raise the running max for the next period.
        imts = [PGA(), SA(0.01), SA(0.05), SA(0.1), SA(0.2)]
        mean = np.array([[0.4, 0.5],      # PGA
                         [0.3, 0.6],      # SA(0.01) dips on site 0
                         [0.5, 0.4],      # SA(0.05) dips on site 1
                         [0.45, 0.65],    # SA(0.1) dips on site 0
                         [0.1, 0.1]])     # SA(0.2) outside window
        mod._apply_short_period_monotone(mean, imts, 0.1)
        aae(mean[0], [0.4, 0.5])          # PGA unchanged
        aae(mean[1], [0.4, 0.6])          # SA(0.01) lifted on site 0
        aae(mean[2], [0.5, 0.6])          # SA(0.05) lifted on site 1
        aae(mean[3], [0.5, 0.65])         # SA(0.1) lifted on site 0
        aae(mean[4], [0.1, 0.1])          # SA(0.2) unchanged

    def test_helper_noop_disabled(self):
        imts = [PGA(), SA(0.01), SA(0.1)]
        mean = np.array([[0.5, 0.5], [0.3, 0.3], [0.8, 0.8]])
        before = mean.copy()
        mod._apply_short_period_monotone(mean, imts, 0.0)
        aae(mean, before)

    def test_helper_noop_single_eligible(self):
        imts = [PGA(), SA(0.5)]
        mean = np.array([[0.5, 0.5], [0.1, 0.1]])
        before = mean.copy()
        mod._apply_short_period_monotone(mean, imts, 0.1)
        aae(mean, before)

    def test_end_to_end_monotone_short_periods_only(self):
        # With max_T spanning every IMT, the summed mean must be
        # non-decreasing across periods.
        imts = IMTS
        periods = [SA(s[3:-1]).period if s.startswith("SA(") else 0.0
                   for s in imts]
        base = valid.gsim(BASE_GSIM)
        off = GridAdjustedGMPE(
            gmpe_name=BASE_GSIM, grid_hdf5_file=GRID_HDF5)
        monotone = self._make(floor=10.0)
        cmaker = simple_cmaker([base, off, monotone], imts)
        ctx = cmaker.new_ctx(len(LATS))
        for k, v in dict(mag=6.0, rake=0.0, hypo_depth=10.0, vs30=760.0,
                         rrup=np.array([10.0, 20.0, 30.0, 50.0]),
                         rjb=np.array([10.0, 20.0, 30.0, 50.0]),
                         lat=LATS, lon=LONS,
                         hypo_lat=0.0, hypo_lon=0.0).items():
            setattr(ctx, k, v)
        out = cmaker.get_mean_stds([ctx])
        mean_off, mean_mono = out[0, 1], out[0, 2]
        order = sorted(range(len(imts)), key=lambda m: periods[m])
        running = mean_off[order[0]]
        for m in order:
            expected = np.maximum(mean_off[m], running)
            aae(mean_mono[m], expected)
            running = expected

