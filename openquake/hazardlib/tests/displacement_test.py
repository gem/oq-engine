# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2026 GEM Foundation
#
# OpenQuake is free software: you can redistribute it and/or modify it
# under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# OpenQuake is distributed in the hope that it will be useful, but
# WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with OpenQuake. If not, see <http://www.gnu.org/licenses/>.

"""Tests for the PFD rate kernel."""
from types import SimpleNamespace

import numpy as np
import pytest

from openquake.hazardlib.calc.displacement import (
    location_weight, calc_rupture_contribution, calc_rates,
    collapse_downdip, explicit_ruptures, get_lower_depth, SurfaceRuptures,
    FLOATING_CODES)
from openquake.hazardlib import nrml
from openquake.hazardlib.calc.filters import split_source
from openquake.hazardlib.contexts import ContextMaker
from openquake.hazardlib.geo import Line, Point, geodetic
from openquake.hazardlib.geo.surface.kite_fault import KiteSurface
from openquake.hazardlib.lt import to_surface
from openquake.hazardlib.mfd import EvenlyDiscretizedMFD
from openquake.hazardlib.scalerel import WC1994
from openquake.hazardlib.source import (
    ComplexFaultSource, KiteFaultSource, SimpleFaultSource)
from openquake.hazardlib.source.complex_fault import whole_fault_mesh
from openquake.hazardlib.sourceconverter import SourceConverter
from openquake.hazardlib.sourcewriter import write_source_model
from openquake.hazardlib.tom import PoissonTOM


class FakeCtx:
    def __init__(self, rtor, sids=None, rate=2.0):
        self.rtor = np.asarray(rtor, dtype=float)
        n = len(self.rtor)
        self.sids = np.arange(n, dtype=np.int64) if sids is None \
            else np.asarray(sids, dtype=np.int64)
        self.occurrence_rate = np.full(n, float(rate))

    def __len__(self):
        return len(self.rtor)


class FakeAdapter:
    """Adapter stub returning fixed arrays; records nothing."""
    def __init__(self, definition='principal', sr=1.0, fd=0.5):
        self.model = type('M', (), {'DISPLACEMENT_DEFINITION': definition})()
        self.sr = sr
        self.fd = fd  # float -> broadcast over displacement levels

    def compute_primary_sr(self, ctx, red_cfg):
        return np.full(len(ctx), self.sr)

    def compute_primary_fd(self, ctx, imls, red_cfg):
        return np.full((len(ctx), len(imls)), self.fd)

    def compute_secondary_sr(self, ctx, red_cfg):
        return np.full(len(ctx), self.sr)

    def compute_secondary_fd(self, ctx, imls, red_cfg):
        return np.full((len(ctx), len(imls)), self.fd)


IMLS = np.array([0.1, 1.0])


# --------------------------------------------------------------------------
# location weight
# --------------------------------------------------------------------------
def test_location_weight_boxcar():
    r = np.array([0.0, 0.05, 0.1, 0.10001, 0.5])
    np.testing.assert_array_equal(
        location_weight(r, r_threshold_km=0.1, r_sigma_km=0.0),
        [1.0, 1.0, 1.0, 0.0, 0.0])


def test_location_weight_gaussian_pinned_and_truncated():
    sigma = 1.0
    r = np.array([0.0, 0.5, 1.0, 2.0, 2.5])
    wp = location_weight(r, r_threshold_km=0.1, r_sigma_km=sigma)
    assert wp[0] == 1.0                       # pinned on the trace
    assert wp[4] == 0.0                       # truncated beyond +/-2 sigma
    expected = np.exp(-r[:4] ** 2 / (2 * sigma ** 2))
    np.testing.assert_allclose(wp[:4], expected, rtol=1e-15)
    # monotone non-increasing in |r|
    assert np.all(np.diff(wp) <= 0)
    # h plays no role on the Gaussian path
    np.testing.assert_array_equal(
        wp, location_weight(r, r_threshold_km=99.0, r_sigma_km=sigma))


def test_location_weight_symmetric():
    np.testing.assert_array_equal(
        location_weight(np.array([-0.05, 0.05]), 0.1, 0.0), [1.0, 1.0])


# --------------------------------------------------------------------------
# rupture contribution
# --------------------------------------------------------------------------
def test_contribution_boxcar_complementary_split():
    ctx = FakeCtx([0.0, 0.1, 0.5])
    adapters = {
        'primary_sr': FakeAdapter(sr=1.0),
        'primary_fd': FakeAdapter(fd=0.5),
        'secondary_sr': FakeAdapter(sr=1.0),
        'secondary_fd': FakeAdapter(fd=0.3),
    }
    principal, distributed = calc_rupture_contribution(
        ctx, adapters, IMLS, r_threshold_km=0.1, r_sigma_km=0.0)
    # W_p = [1, 1, 0]; G = [0, 0, 1]; rate = 2
    # principal[s, d] = rate * P_fd * W_p[s] (P_fd is level-independent here)
    np.testing.assert_allclose(
        principal, [[1.0, 1.0], [1.0, 1.0], [0.0, 0.0]], rtol=1e-15)
    np.testing.assert_allclose(
        distributed, [[0.0, 0.0], [0.0, 0.0], [0.6, 0.6]], rtol=1e-15)


def test_contribution_gaussian_complementary_split():
    ctx = FakeCtx([0.0, 0.5, 0.9, 2.5])
    adapters = {
        'primary_sr': FakeAdapter(sr=1.0),
        'primary_fd': FakeAdapter(fd=0.5),
        'secondary_sr': FakeAdapter(sr=0.8),
        'secondary_fd': FakeAdapter(fd=0.3),
    }
    principal, distributed = calc_rupture_contribution(
        ctx, adapters, IMLS, r_threshold_km=0.1, r_sigma_km=1.0)
    wp = np.exp(-ctx.rtor ** 2 / 2.0)
    wp[3] = 0.0  # truncated beyond 2 sigma
    # principal = rate * P_fd * W_p ; distributed = rate * 0.8*0.3 * (1 - W_p)
    np.testing.assert_allclose(
        principal, 2 * 0.5 * wp[:, None] * np.ones((4, 2)), rtol=1e-15)
    np.testing.assert_allclose(
        distributed, 2 * 0.8 * 0.3 * (1 - wp)[:, None] * np.ones((4, 2)),
        rtol=1e-15)
    assert np.all(distributed[0] == 0.0)  # on the trace G = 0


def _excluding_adapter(r_min_km):
    adapter = FakeAdapter(fd=0.3)
    adapter.model.APPLICABILITY_RANGE = {'r_min_km': r_min_km}
    return adapter


def test_declared_near_trace_exclusion_zeroes_distributed():
    """Visini-style r_min_km: the distributed regression is undefined
    inside it, so those sites keep the principal term only."""
    ctx = FakeCtx([0.0, 0.004, 0.006, 0.5])
    adapters = {
        'primary_fd': FakeAdapter(fd=0.5),
        'secondary_sr': FakeAdapter(sr=0.8),
        'secondary_fd': _excluding_adapter(0.005),
    }
    principal, distributed = calc_rupture_contribution(
        ctx, adapters, IMLS, r_threshold_km=0.1, r_sigma_km=1.0)
    wp = np.exp(-ctx.rtor ** 2 / 2.0)
    expected = 2 * 0.8 * 0.3 * (1 - wp)[:, None] * np.ones((4, 2))
    expected[:2] = 0.0  # |r| < 5 m
    np.testing.assert_allclose(distributed, expected, rtol=1e-15)
    np.testing.assert_allclose(
        principal, 2 * 0.5 * wp[:, None] * np.ones((4, 2)), rtol=1e-15)


def test_no_declared_exclusion_leaves_distributed_unchanged():
    ctx = FakeCtx([0.004, 0.5])
    adapters = {
        'primary_fd': FakeAdapter(fd=0.5),
        'secondary_sr': FakeAdapter(sr=0.8),
        'secondary_fd': FakeAdapter(fd=0.3),
    }
    _, distributed = calc_rupture_contribution(
        ctx, adapters, IMLS, r_threshold_km=0.1, r_sigma_km=1.0)
    wp = np.exp(-ctx.rtor ** 2 / 2.0)
    np.testing.assert_allclose(
        distributed, 2 * 0.8 * 0.3 * (1 - wp)[:, None] * np.ones((2, 2)),
        rtol=1e-15)


def test_missing_primary_sr_defaults_to_one():
    ctx = FakeCtx([0.0])
    adapters = {'primary_fd': FakeAdapter(fd=1.0)}
    principal, distributed = calc_rupture_contribution(
        ctx, adapters, IMLS, r_threshold_km=0.1, r_sigma_km=0.0)
    np.testing.assert_allclose(principal, [[2.0, 2.0]])
    np.testing.assert_allclose(distributed, [[0.0, 0.0]])


def test_aggregate_model_single_bucket():
    ctx = FakeCtx([0.0, 0.5])
    adapters = {
        'primary_fd': FakeAdapter(definition='aggregate', fd=0.4),
        # a secondary slot would double count; the kernel must ignore it
        'secondary_fd': FakeAdapter(fd=0.9),
    }
    principal, distributed = calc_rupture_contribution(
        ctx, adapters, IMLS, r_threshold_km=0.1, r_sigma_km=0.0)
    np.testing.assert_allclose(
        principal, [[0.8, 0.8], [0.0, 0.0]], rtol=1e-15)
    np.testing.assert_allclose(distributed, np.zeros((2, 2)))


# --------------------------------------------------------------------------
# rate accumulation
# --------------------------------------------------------------------------
def test_calc_rates_accumulates_and_handles_duplicate_sids():
    adapters = {'primary_fd': FakeAdapter(fd=1.0)}
    ctx1 = FakeCtx([0.0, 0.0], sids=[0, 0], rate=1.0)
    ctx2 = FakeCtx([0.0], sids=[0], rate=3.0)
    rates, principal, distributed = calc_rates(
        [ctx1, ctx2], n_sites=2, adapters=adapters, imls=IMLS,
        r_threshold_km=0.1, r_sigma_km=0.0)
    # site 0 gets 1*1 + 1*1 (two rows) + 3*1 = 5 per level; site 1 gets 0
    np.testing.assert_allclose(rates, [[5.0, 5.0], [0.0, 0.0]])
    np.testing.assert_allclose(rates, principal + distributed)


def test_calc_rates_shape_mismatch_raises():
    adapters = {'primary_fd': FakeAdapter(fd=1.0)}
    ctx = FakeCtx([0.0, 0.0], sids=[0])  # 2 rtor rows, 1 sid
    with pytest.raises(ValueError, match="shape mismatch"):
        calc_rates([ctx], n_sites=1, adapters=adapters, imls=IMLS,
                   r_threshold_km=0.1, r_sigma_km=0.0)


# --------------------------------------------------------------------------
# down-dip float: geometry, not a probability
# --------------------------------------------------------------------------
class FakeRup:
    def __init__(self, mag, rate, ztor, name=''):
        self.mag = mag
        self.occurrence_rate = rate
        self.name = name
        self.surface = type(
            'S', (), {'get_top_edge_depth': lambda self, z=ztor: z})()


def _simple_fault(mesh, usd=0., lsd=12., dip=60., aspect=1.5,
                  mags=(5.05, 5.55, 6.05, 6.55, 7.05)):
    mfd = EvenlyDiscretizedMFD(
        mags[0], 0.5, [1E-2 / (i + 1) for i in range(len(mags))])
    return SimpleFaultSource(
        'F', 'floating', 'Active Shallow Crust', mfd, mesh, WC1994(),
        aspect, PoissonTOM(1.), usd, lsd,
        Line([Point(10.0, 45.0), Point(10.4, 45.1)]), dip, -90.)


def _rates_by_mag(rups):
    out = {}
    for rup in rups:
        out[rup.mag] = out.get(rup.mag, 0.) + rup.occurrence_rate
    return out


def test_collapse_downdip_fake_ruptures():
    rups = [
        # magnitude 6: 2 positions at the surface with rates 1:3, 2 buried
        FakeRup(6., 1., 0., 'a'), FakeRup(6., 3., 0.005, 'b'),
        FakeRup(6., 2., 1., 'c'), FakeRup(6., 2., 2., 'd'),
        # magnitude 7: the only position is at the surface
        FakeRup(7., 5., 0., 'e'),
        # magnitude 5: never at the surface
        FakeRup(5., .5, 3., 'f'), FakeRup(5., .25, 4., 'g')]
    surf, blind = collapse_downdip(rups, depth_tolerance_km=0.01)
    assert [rup.name for rup in surf] == ['a', 'b', 'e']
    # the whole rate of magnitude 6 (8), split 1:3 as the surface positions
    np.testing.assert_allclose(
        [rup.occurrence_rate for rup in surf], [2., 6., 5.])
    assert blind == {5.: .75}


@pytest.mark.parametrize('mesh', [0.5, 1., 2., 4.])
def test_collapse_downdip_conserves_the_magnitude_rates(mesh):
    # the rate of each magnitude must not depend on the mesh, while the
    # fraction of float positions at the surface does
    src = _simple_fault(mesh)
    mfd_rates = dict(src.get_annual_occurrence_rates())
    allrups = list(src.iter_ruptures())
    n_all = len(allrups)
    at_surface = sum(rup.occurrence_rate for rup in allrups
                     if rup.surface.get_top_edge_depth() <= 0.01)
    surf = SurfaceRuptures(src, 0.01)
    rups = list(surf.iter_ruptures())
    assert surf.blind == {}
    assert len(rups) < n_all
    for rup in rups:
        assert rup.surface.get_top_edge_depth() <= 0.01
        assert rup.surface.original_dip == 60.
    rates = _rates_by_mag(rups)
    assert sorted(rates) == sorted(mfd_rates)
    for mag, rate in mfd_rates.items():
        np.testing.assert_allclose(rates[mag], rate, rtol=1E-12)
    # the positions at the surface are equally likely
    for mag in mfd_rates:
        shares = [rup.occurrence_rate for rup in rups if rup.mag == mag]
        np.testing.assert_allclose(shares, mfd_rates[mag] / len(shares))
    # the bug: the surface fraction acted as a (mesh-dependent) probability
    assert at_surface < 0.8 * sum(mfd_rates.values())
    # the bottom of the source, not of the (shallower) collapsed ruptures
    assert surf.lower_depth == 12.


def test_surface_fraction_depends_on_the_mesh():
    # documents why the fraction N_surf / N_total cannot be a probability
    fractions = []
    for mesh in (0.5, 1., 2., 4.):
        src = _simple_fault(mesh, mags=(5.55,))
        rups = list(src.iter_ruptures())
        n_surf = sum(rup.surface.get_top_edge_depth() <= 0.01
                     for rup in rups)
        fractions.append(n_surf / len(rups))
    assert len(set(np.round(fractions, 6))) == 4
    assert max(fractions) > 2 * min(fractions)


def test_blind_source_gives_no_surface_ruptures():
    # upper seismogenic depth of 2 km: the geometry declares the source
    # blind, there is no top edge at the surface to carry the hazard
    src = _simple_fault(1., usd=2., lsd=14.)
    surf = SurfaceRuptures(src, 0.01)
    assert list(surf.iter_ruptures()) == []
    total = sum(rate for _mag, rate in src.get_annual_occurrence_rates())
    np.testing.assert_allclose(sum(surf.blind.values()), total)
    assert len(surf.blind) == 5


def test_collapse_downdip_with_hypocentre_lists():
    # several ruptures per float position (hypocentre x slip), unequal
    # weights: the rates are still conserved magnitude by magnitude
    hypos = np.array([[0.25, 0.25, 0.3], [0.75, 0.5, 0.7]])
    slips = np.array([[90., 1.]])
    mfd = EvenlyDiscretizedMFD(5.55, 0.5, [1E-2, 5E-3])
    src = SimpleFaultSource(
        'F', 'floating', 'Active Shallow Crust', mfd, 1., WC1994(), 1.5,
        PoissonTOM(1.), 0., 12.,
        Line([Point(10.0, 45.0), Point(10.4, 45.1)]), 60., -90.,
        SimpleNamespace(hypo_list=hypos, slip_list=slips, depth_list=[]))
    rups = list(SurfaceRuptures(src, 0.01).iter_ruptures())
    rates = _rates_by_mag(rups)
    for mag, rate in src.get_annual_occurrence_rates():
        np.testing.assert_allclose(rates[mag], rate, rtol=1E-12)
    weights = sorted({round(rup.occurrence_rate / rups[0].occurrence_rate, 6)
                      for rup in rups if rup.mag == rups[0].mag})
    assert len(weights) == 2  # the 0.3 / 0.7 hypocentre weights survive


def test_tolerance_selects_the_geometry_only():
    # with a tolerance deeper than the second row of the mesh both rows
    # carry the rate: more ruptures, same total rate
    src = _simple_fault(1., mags=(5.55,))
    one = list(SurfaceRuptures(src, 0.01).iter_ruptures())
    two = list(SurfaceRuptures(src, 0.9).iter_ruptures())
    assert len(two) == 2 * len(one)
    np.testing.assert_allclose(sum(r.occurrence_rate for r in one), 1E-2)
    np.testing.assert_allclose(sum(r.occurrence_rate for r in two), 1E-2)


def _first_columns(mesh, rups):
    # the first column of each rupture in the fault mesh, found by looking
    # up all its nodes: an independent check of rup.strike_column
    column = {}
    for (row, col), lon in np.ndenumerate(mesh.lons):
        column[lon, mesh.lats[row, col], mesh.depths[row, col]] = col
    return [min(column[node] for node in zip(
        rup.surface.mesh.lons.flat, rup.surface.mesh.lats.flat,
        rup.surface.mesh.depths.flat) if np.isfinite(node[2]))
        for rup in rups]


def test_collapse_downdip_complex_fault():
    edges = [Line([Point(10.0, 45.0, 0.), Point(10.4, 45.0, 0.)]),
             Line([Point(10.0, 44.95, 8.), Point(10.4, 44.95, 9.)]),
             Line([Point(10.0, 44.9, 15.), Point(10.4, 44.9, 17.)])]
    mfd = EvenlyDiscretizedMFD(5.55, 0.5, [1E-2, 5E-3, 1E-3])
    src = ComplexFaultSource(
        'C', 'complex', 'Active Shallow Crust', mfd, 2., WC1994(), 1.5,
        PoissonTOM(1.), edges, -90.)
    assert src.code in FLOATING_CODES
    # the generator records the position along strike of each rupture
    allrups = list(src.iter_ruptures())
    mesh = whole_fault_mesh(tuple(
        tuple((p.longitude, p.latitude, p.depth) for p in edge.points)
        for edge in edges), 2.)[0]
    assert [rup.strike_column for rup in allrups] == _first_columns(
        mesh, allrups)
    surf = SurfaceRuptures(src, 0.01)
    rups = list(surf.iter_ruptures())
    assert 0 < len(rups) < len(allrups)
    rates = _rates_by_mag(rups)
    for mag, rate in src.get_annual_occurrence_rates():
        np.testing.assert_allclose(rates[mag], rate, rtol=1E-12)
    assert surf.lower_depth == 17.  # the deepest point of the edges
    for rup in rups:  # no declared dip: the dip of the rupture is used
        assert not hasattr(rup.surface, 'original_dip')


def test_surface_ruptures_is_a_view_of_the_source():
    src = _simple_fault(2.)
    surf = SurfaceRuptures(src, 0.01)
    assert surf.source_id == 'F' and surf.code == src.code
    assert surf.rake == -90.
    assert getattr(surf, 'location', None) is None
    with pytest.raises(AttributeError):
        surf.missing_attribute


def test_lower_depth_of_kite_fault():
    # the deepest point of the profiles, whatever the ruptures generated by
    # the MFD reach (here only 10 km), and whatever profile it is on
    profiles = [Line([Point(10.0, 45.0, 0.), Point(10.0, 45.1, 12.)]),
                Line([Point(10.1, 45.0, 0.), Point(10.1, 45.1, 15.)]),
                Line([Point(10.2, 45.0, 0.), Point(10.2, 45.1, 9.)])]
    mesh = SimpleNamespace(depths=np.array([[0., 5.], [5., 10.]]))
    rup = SimpleNamespace(surface=SimpleNamespace(mesh=mesh))
    assert get_lower_depth(SimpleNamespace(profiles=profiles), [rup]) == 15.


def _padded_kite(depths=(15., 12., 9., 6.)):
    # a kite surface whose profiles end at the given depths
    profiles = [Line([Point(10. + .05 * i, 45., 0.),
                      Point(10. + .05 * i, 45. - depth / 111.2, depth)])
                for i, depth in enumerate(depths)]
    return KiteSurface.from_profiles(profiles, 2., 2.)


@pytest.mark.parametrize('mesh', [2., 4.])
def test_kite_fault_keeps_its_simple_geometry(mesh, tmp_path):
    # a kite fault built from a simple fault keeps its geometry: its
    # profiles are columns of a simple fault mesh, whose bottom misses the
    # lower seismogenic depth of 12 km (12.2 km at 2 km, 10.5 km at 4 km)
    kite = KiteFaultSource.from_simple_fault(
        _simple_fault(mesh, mags=(6.05, 6.55)))
    bottom = max(np.nanmax(pro.coo[:, 2]) for pro in kite.profiles)
    assert abs(bottom - 12.) > .2
    assert get_lower_depth(kite) == 12.
    rups = list(SurfaceRuptures(kite, 0.01).iter_ruptures())
    assert rups
    for rup in rups:
        assert rup.surface.original_dip == 60.
    # and the source writer writes it, not the profiles sampled from it
    fname = str(tmp_path / 'kite.xml')
    write_source_model(fname, [kite])
    [[back]] = nrml.to_python(
        fname, SourceConverter(1., mesh, width_of_mfd_bin=.1))
    assert back.simple_geometry['lower_seismogenic_depth'] == 12.
    assert back.simple_geometry['dip'] == 60.
    np.testing.assert_allclose(
        np.concatenate([pro.coo for pro in back.profiles]),
        np.concatenate([pro.coo for pro in kite.profiles]))


@pytest.mark.parametrize('depth', [0., 3., 5.])
def test_kite_writer_trace_depth(tmp_path, depth):
    # a trace below the surface cannot be written as a simpleFaultGeometry
    # (it would move the fault by 5.2 km at 3 km): the profiles are written
    sf = _simple_fault(2., usd=5., lsd=15., dip=30., mags=(6.05, 6.55))
    sf.fault_trace = Line([Point(1., 0., depth), Point(1.7, 0., depth)])
    src = KiteFaultSource.from_simple_fault(sf)
    fname = str(tmp_path / 'kite.xml')
    write_source_model(fname, [src])
    [[back]] = nrml.to_python(
        fname, SourceConverter(1., 2., width_of_mfd_bin=.1))
    a, b = src.profiles[0][0], back.profiles[0][0]
    # the profile writer rounds the coordinates to 4 decimals
    assert geodetic.geodetic_distance(a.x, a.y, b.x, b.y) < .01
    assert b.depth == 5.
    if depth == 0.:
        assert back.simple_geometry['upper_seismogenic_depth'] == 5.
    else:
        assert back.simple_geometry is None


def test_kite_simple_geometry_bent_trace_and_steps(tmp_path):
    # the whole declaration survives the round trip, with the floating
    # steps, and is kept by the sources split by magnitude
    sf = _simple_fault(2., usd=5., lsd=15., dip=30., mags=(6.05, 6.55))
    sf.fault_trace = Line([Point(1., -.2), Point(1.4, 0.), Point(1.7, 0.)])
    src = KiteFaultSource.from_simple_fault(sf, .5, .75)
    fname = str(tmp_path / 'kite.xml')
    write_source_model(fname, [src])
    conv = SourceConverter(1., 2., width_of_mfd_bin=.1,
                           floating_x_step=.5, floating_y_step=.75)
    [[back]] = nrml.to_python(fname, conv)
    assert back.simple_geometry['upper_seismogenic_depth'] == 5.
    np.testing.assert_array_equal(back.simple_geometry['fault_trace'].coo,
                                  sf.fault_trace.coo)
    assert (back.floating_x_step, back.floating_y_step) == (.5, .75)
    assert src.count_ruptures() == back.count_ruptures() > 0
    parts = split_source(back)
    assert len(parts) == 2
    for part in parts:
        assert part.simple_geometry['lower_seismogenic_depth'] == 15.
        assert part.simple_geometry['dip'] == 30.


def test_explicit_ruptures_by_declared_bottom():
    # the explicit ruptures of a non-parametric source have each their own
    # surface, hence their own declared bottom (None: the mesh decides),
    # and a view of the source yielding the rupture only, with its ID
    surfaces = [_padded_kite(), SimpleNamespace(),
                SimpleNamespace(original_zbot=12.), SimpleNamespace()]
    rups = [SimpleNamespace(surface=surface) for surface in surfaces]
    src = SimpleNamespace(source_id='E', offset=41,
                          iter_ruptures=lambda: iter(rups))
    pairs = explicit_ruptures(src)
    assert [depth for depth, _view in pairs] == [15., None, 12., None]
    for idx, (_depth, view) in enumerate(pairs):
        assert list(view.iter_ruptures()) == [rups[idx]]
        assert view.offset == 41 + idx and view.source_id == 'E'


def test_lower_depth_of_characteristic_surfaces():
    # the deepest declared point, not the deepest point of the mesh: the
    # mesh of a kite surface whose profiles end at 15, 12, 9 and 6 km is
    # padded with NaNs and reaches 11.3 km only (2 km mesh)
    kite = _padded_kite()
    assert np.isnan(kite.mesh.depths).any()
    assert np.nanmax(kite.mesh.depths) < 11.5
    assert get_lower_depth(SimpleNamespace(surface=kite)) == 15.
    # the deepest profile is not the first one
    kite = _padded_kite((9., 15., 12., 6.))
    assert np.nanmax(kite.mesh.depths) < 14.
    assert get_lower_depth(SimpleNamespace(surface=kite)) == 15.
    kite = _padded_kite()
    # several sections: the deepest of their declared points
    simple = SimpleNamespace(original_zbot=18.)
    multi = SimpleNamespace(surfaces=[kite, simple])
    assert get_lower_depth(SimpleNamespace(surface=multi)) == 18.
    # a section with nothing declared (a planar one): the mesh decides
    multi = SimpleNamespace(surfaces=[kite, SimpleNamespace()])
    assert get_lower_depth(SimpleNamespace(surface=multi)) is None


def test_lower_depth_of_geometry_uncertainties():
    # a characteristicFaultGeometryAbsolute branch of the source model logic
    # tree builds the surfaces again: they keep their declared depths too
    simple = ('simpleFaultGeometry',
              ([(10., 45.), (10.2, 45.)], 0., 9., 60., 4.))
    complex_ = ('complexFaultGeometry', ([
        [(10.3, 45., 0.), (10.5, 45., 0.)],
        [(10.3, 44.9, 13.), (10.5, 44.9, 17.)]], 4.))
    surface = to_surface([simple])
    assert np.nanmax(surface.mesh.depths) > 10.
    assert get_lower_depth(SimpleNamespace(surface=surface)) == 9.
    # and the declared dip, not the one of the mesh, as the converter
    assert abs(surface.get_dip() - 60.) > 1e-4
    assert surface.original_dip == 60.
    # Conventional GSIMs use the mesh bottom, even with a declared depth.
    rup = SimpleNamespace(surface=surface)
    assert ContextMaker._get_zbot(rup, None) == np.nanmax(surface.mesh.depths)
    surface = to_surface([simple, complex_])
    assert get_lower_depth(SimpleNamespace(surface=surface)) == 17.


def _rup(top, col, rate=1.):
    return SimpleNamespace(
        mag=6., occurrence_rate=rate, strike_column=col,
        surface=SimpleNamespace(get_top_edge_depth=lambda: top))


def test_collapse_downdip_by_column():
    # column 0 has three positions down dip, column 1 only one
    rups = [_rup(0., 0), _rup(2., 0), _rup(4., 0), _rup(0., 1)]
    out, blind = collapse_downdip(rups, 0.1)
    assert [rup.occurrence_rate for rup in out] == [3., 1.]
    assert blind == {}
    # a column with no position at the surface is blind there
    rups = [_rup(0., 0), _rup(2., 1), _rup(2., 1)]
    out, blind = collapse_downdip(rups, 0.1)
    assert [rup.occurrence_rate for rup in out] == [1.]
    assert blind == {6.: 2.}
    # the blind rates of the columns of a magnitude are added
    rups = [_rup(0., 0), _rup(2., 1), _rup(2., 1), _rup(3., 2)]
    out, blind = collapse_downdip(rups, 0.1)
    assert blind == {6.: 3.}


def tapered_kite(mesh_spacing=2.5):
    # the depth of the fault decreases along strike, from 15 to 6 km, so the
    # number of positions down dip changes along strike
    profiles = [Line([Point(lon, 0., 0.), Point(lon, lat, depth)])
                for lon, lat, depth in [(0., .001, 15.), (.1, .01, 12.),
                                        (.2, .02, 9.), (.3, .03, 6.)]]
    return KiteFaultSource(
        'kite', 'kite', 'Active Shallow Crust',
        EvenlyDiscretizedMFD(5.85, .1, [1E-2]), mesh_spacing, WC1994(), 1.,
        PoissonTOM(1.), profiles, 90., floating_x_step=0, floating_y_step=0)


def test_collapse_keeps_the_rate_of_each_position_along_strike():
    src = tapered_kite()
    allrups = list(src.iter_ruptures())
    # the generator records the position along strike of each rupture
    assert [rup.strike_column for rup in allrups] == _first_columns(
        src.surface.mesh, allrups)
    expected = {}  # rate of each column, summed down dip
    for rup in allrups:
        expected[rup.strike_column] = (
            expected.get(rup.strike_column, 0.) + rup.occurrence_rate)
    assert max(expected.values()) > 1.5 * min(expected.values())
    # every column has a position at the surface, so none is blind
    assert {rup.strike_column for rup in allrups
            if rup.surface.get_top_edge_depth() <= 0.1} == set(expected)
    surf = SurfaceRuptures(src, 0.1)
    got = {}
    for rup in surf.iter_ruptures():
        got[rup.strike_column] = (
            got.get(rup.strike_column, 0.) + rup.occurrence_rate)
    assert got == pytest.approx(expected, rel=1e-12)
    assert surf.blind == {}


def test_rupture_without_column_is_an_error():
    # a rupture of a kite or complex fault with no recorded position along
    # strike: sharing the rate of its magnitude over the whole fault would
    # move the rate of the blind positions to the positions at the surface
    src = tapered_kite()
    rups = list(src.iter_ruptures())
    del rups[0].strike_column
    fake = SimpleNamespace(code=src.code, source_id='kite',
                           iter_ruptures=lambda **kw: iter(rups))
    with pytest.raises(ValueError, match='position along strike is unknown'):
        list(SurfaceRuptures(fake, 0.01).iter_ruptures())


def test_hypocentral_depths_are_not_used():
    # a hypocentral depth of 10 km leaves no rupture at the surface: the
    # depths are not used, the ruptures float over the whole width, as
    # without them (the source itself is not changed)
    def source(depths):
        return SimpleFaultSource(
            'F', 'floating', 'Active Shallow Crust',
            EvenlyDiscretizedMFD(6.05, .5, [1E-2]), 1., WC1994(), 1.5,
            PoissonTOM(1.), 0., 12.,
            Line([Point(10.0, 45.0), Point(10.4, 45.1)]), 60., -90.,
            SimpleNamespace(hypo_list=(), slip_list=(), depth_list=depths))
    src = source([(1., 10.)])
    assert not [rup for rup in src.iter_ruptures()
                if rup.surface.get_top_edge_depth() <= 0.01]
    nrup = src.num_ruptures  # counted with the depths
    surf = SurfaceRuptures(src, 0.01)
    rups = list(surf.iter_ruptures())
    assert surf.hypo_depths_ignored and src.hypo_depth_list
    assert surf.num_ruptures == source([]).num_ruptures > nrup
    ref = list(SurfaceRuptures(source([]), 0.01).iter_ruptures())
    np.testing.assert_allclose([rup.occurrence_rate for rup in rups],
                               [rup.occurrence_rate for rup in ref])
    np.testing.assert_allclose(sum(rup.occurrence_rate for rup in rups),
                               1E-2)
