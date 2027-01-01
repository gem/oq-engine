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
from unittest import mock

import numpy
import pandas
import pytest
from pyproj import Transformer
from scipy import stats

from openquake.baselib.performance import Monitor
from openquake.hazardlib.calc.gmf import (
    F32, WINDOW_STEP, EventSamplingGrid, GmfComputer,
    _dense_correlation_bytes, _truncated_normals, dense_factor_bytes)
from openquake.hazardlib.const import StdDev
from openquake.hazardlib.correlation_models.base import CorrelationContext
from openquake.hazardlib.correlation_models.circulant_embedding import (
    CirculantEmbeddingFactor, EmbeddingError)
from openquake.hazardlib.correlation_models.local_kriging import (
    IrregularGridFactor)
from openquake.hazardlib.correlation_models.cross_imt.baker_jayaram_2008 \
    import BakerJayaram2008
from openquake.hazardlib.correlation_models.spatial.heresi_miranda_2019 \
    import HeresiMiranda2019
from openquake.hazardlib.correlation_models.spatial.jayaram_baker_2009 import (
    JayaramBaker2009)
from openquake.hazardlib.correlation_models.spatial_cross_imt.du_ning_2021 \
    import DuNing2021
from openquake.hazardlib.correlation_models.spatial_cross_imt.\
    loth_baker_2013 import LothBaker2013
from openquake.hazardlib.imt import PGA, SA
from openquake.hazardlib.site import SiteCollection
from openquake.hazardlib.contexts import simple_cmaker
from openquake.hazardlib.source.rupture import EBRupture
from openquake.hazardlib.tests.calc import _conditioned_gmfs_test_data as data


IMTS = [PGA(), SA(0.3)]


EPS = 1E-12

def build_computer(sites, factor=None, seed=7):
    computer = GmfComputer.__new__(GmfComputer)
    computer.cmaker = SimpleNamespace(
        truncation_level_within=3,
        oq=SimpleNamespace(correlation_strategy='circulant_embedding'))
    computer.M = len(IMTS)
    computer.N = len(sites)
    computer.rng = numpy.random.default_rng(seed)
    computer.within_event_model = DuNing2021()
    computer.sites = sites
    computer.imts = IMTS
    computer.correlation_context = CorrelationContext(mag=6.5)
    computer._within_event_factor = None
    computer._ce_factor = factor
    computer._ce_checked = factor is not None
    return computer


def regular_sites(shape, spacing=1_000):
    y, x = numpy.indices(shape)
    transformer = Transformer.from_crs(32610, 4326, always_xy=True)
    lons, lats = transformer.transform(
        500_000 + (x.ravel() - x.mean()) * spacing,
        4_200_000 + y.ravel() * spacing)
    return SiteCollection.from_points(lons, lats)


def build_full_computer(num_events=5, truncation_level=99):
    """Return a small, fully operational CE GMF computer."""
    cmaker = simple_cmaker(
        [data.ZeroMeanGMM()], ['PGA', 'SA(0.3)'],
        truncation_level=truncation_level)
    cmaker.oq.calculation_mode = 'scenario'
    cmaker.oq.correlation_strategy = 'circulant_embedding'
    cmaker.gmf_mon = Monitor()
    cmaker.gid = numpy.array([0])
    ebr = EBRupture(
        data.RUP, source_id=0, trt_smr=0, n_occ=num_events,
        id=0, e0=0)
    ebr.seed = 7
    return GmfComputer(
        ebr, regular_sites((2, 3)), cmaker, DuNing2021())


def collect_batches(batch_size):
    computer = build_full_computer()
    with mock.patch.object(
            GmfComputer, '_ce_batch_size', return_value=batch_size):
        batches = list(computer.compute_all_batches())
    return pandas.concat([batch[0] for batch in batches]), batches


@pytest.mark.parametrize('model_cls', [DuNing2021, LothBaker2013])
def test_ce_selection(model_cls):
    complete = regular_sites((2, 3))
    sites = complete.filtered([4, 0, 2])
    computer = build_computer(sites)
    computer.within_event_model = model_cls()
    factor = computer._get_ce_factor()

    assert isinstance(factor, CirculantEmbeddingFactor)
    assert factor.grid_shape == (2, 3)
    assert factor.output_size == len(IMTS) * len(sites)
    numpy.testing.assert_array_equal(factor.site_indices, [4, 0, 2])


@pytest.mark.parametrize('event', [False, True])
def test_fine_regular_grid(event):
    # At 100 m spacing the embedding fails even at the last multiplier.
    # 24 x 24 sites and two IMTs exceed the dense speed threshold.
    computer = build_computer(regular_sites((24, 24), spacing=100))
    if event:
        computer.event_grid = EventSamplingGrid(computer.sites)
        computer.cmaker.oq.within_event_correlation_params = {}
    factor = computer._sampling_factor(1024 ** 3)
    samples = computer.rng.standard_normal((factor.input_size, 2))
    fields = factor.apply(samples)
    assert fields.shape == (computer.N * computer.M, 2)
    assert numpy.isfinite(fields).all()
    with pytest.raises(ValueError, match='budget'):
        computer._sampling_factor(1)


def test_ce_selection_with_off_grid_complete_sites():
    # Station data extends the complete collection even when distant stations
    # are absent from the sites affected by the rupture.
    complete = regular_sites((3, 4))
    sites = complete.filtered(numpy.arange(11))
    complete.extend(
        [float(complete.lons[0]) + 2],
        [float(complete.lats[0]) + 2])
    computer = build_computer(sites)

    factor = computer._get_ce_factor()

    assert factor.grid_shape == (3, 4)
    assert factor.output_size == len(IMTS) * len(sites)
    numpy.testing.assert_array_equal(factor.site_indices, numpy.arange(11))


def test_ce_batches():
    # Event-major random draws make the result independent of how the
    # configured workspace divides the realizations into FFT batches.
    sites = regular_sites((2, 3))
    factor = CirculantEmbeddingFactor.build(
        DuNing2021(), IMTS, (2, 3), 1.0)
    fixed = factor.spectral_root.nbytes
    per_realization = factor.workspace_bytes_per_realization

    first = build_computer(sites, factor)
    with mock.patch(
            'openquake.hazardlib.calc.gmf._correlation_budget',
            return_value=fixed + 2 * per_realization):
        batches = first._draw_within_eps(5)

    second = build_computer(sites, factor)
    with mock.patch(
            'openquake.hazardlib.calc.gmf._correlation_budget',
            return_value=fixed + 5 * per_realization):
        single = second._draw_within_eps(5)

    numpy.testing.assert_allclose(batches, single, atol=1E-6)
    assert batches.shape == (len(IMTS), len(sites), 5)
    assert batches.dtype == F32


def test_truncated_normals():
    # The low-memory inverse-CDF draw is equivalent to SciPy's sampler.
    expected = stats.truncnorm(-3, 3).rvs(
        (3, 4), numpy.random.default_rng(9))
    actual = _truncated_normals(
        (3, 4), 3, numpy.random.default_rng(9))
    numpy.testing.assert_allclose(actual, expected, atol=EPS)


def test_gmf_batches():
    # Changing the output batch size must not change seeded realizations.
    single, one_batch = collect_batches(5)
    chunked, three_batches = collect_batches(2)

    assert [len(batch[0]) for batch in three_batches] == [12, 12, 6]
    assert [batch[2] for batch in three_batches] == [False, False, True]
    assert one_batch[0][2]
    numpy.testing.assert_array_equal(single.eid, chunked.eid)
    numpy.testing.assert_array_equal(single.sid, chunked.sid)
    numpy.testing.assert_array_equal(single.rlz, chunked.rlz)
    numpy.testing.assert_allclose(
        single[['PGA', 'SA(0.3)']], chunked[['PGA', 'SA(0.3)']])
    numpy.testing.assert_array_equal(
        chunked.eid, numpy.repeat(numpy.arange(5), 6))


def test_median_ignores_correlation_model():
    computer = build_full_computer(truncation_level=0)
    with mock.patch.object(
            computer.within_event_model, 'factor',
            side_effect=AssertionError('correlation model was used')):
        gmfs = computer.compute_all()

    assert len(gmfs) == 30
    numpy.testing.assert_array_equal(gmfs[['PGA', 'SA(0.3)']], 1.)


def test_empty_gsim():
    # An event-based rupture can have no events assigned to one GSIM.
    class OtherGMM(data.ZeroMeanGMM):
        pass

    gsims = {
        data.ZeroMeanGMM(): numpy.array([0], numpy.uint32),
        OtherGMM(): numpy.array([1], numpy.uint32)}
    cmaker = simple_cmaker(gsims, ['PGA', 'SA(0.3)'])
    cmaker.oq.calculation_mode = 'event_based'
    cmaker.gmf_mon = Monitor()
    cmaker.gid = numpy.array([0, 1])
    ebr = EBRupture(
        data.RUP, source_id=0, trt_smr=0, n_occ=1, id=0, e0=0)
    ebr.seed = 7
    computer = GmfComputer(
        ebr, regular_sites((2, 3)), cmaker, DuNing2021())
    get_eps = computer.between_event_model.get_inter_eps

    def reject_empty(imts, num_events, rng):
        assert num_events
        return get_eps(imts, num_events, rng)

    with mock.patch.object(
            computer.between_event_model, 'get_inter_eps',
            side_effect=reject_empty):
        batches = list(computer.compute_all_batches())

    assert len(batches) == 1
    assert len(batches[0][0]) == 6


def test_ce_scaled_once():
    # CE returns normalized correlated residuals, so the target-site phi is
    # applied afterward and the legacy spatial factor must not run again.
    computer = GmfComputer.__new__(GmfComputer)
    computer.cmaker = SimpleNamespace(
        oq=SimpleNamespace(
            mea_tau_phi=False,
            correlation_strategy='circulant_embedding'),
        truncation_level_within=3,
        truncation_level_between=3)
    computer.within_event_model = JayaramBaker2009(False)
    computer._ce_factor = object()
    computer.between_eps = numpy.zeros((2, 1), F32)
    computer.sig = numpy.zeros((2, 1), F32)
    mean = numpy.zeros(2, F32)
    tau = numpy.zeros(2, F32)
    phi = numpy.array([0.5, 1.5], F32)
    within_eps = numpy.array([[1.0, 2.0], [3.0, 4.0]], F32)
    gsim = SimpleNamespace(DEFINED_FOR_STANDARD_DEVIATION_TYPES={
        StdDev.INTER_EVENT, StdDev.INTRA_EVENT})

    with mock.patch.object(
            computer.within_event_model, 'apply_correlation',
            side_effect=AssertionError('correlated twice')):
        gmfs = computer._compute(
            (mean, numpy.ones(2, F32), tau, phi), 0, PGA(), gsim,
            within_eps, numpy.array([0, 1]))

    numpy.testing.assert_allclose(
        gmfs, numpy.exp(phi[:, numpy.newaxis] * within_eps))


def test_memory_guard():
    computer = build_computer(regular_sites((2, 3)))
    computer.within_event_model = HeresiMiranda2019()
    with mock.patch(
            'openquake.hazardlib.calc.gmf._correlation_budget',
            return_value=1):
        with pytest.raises(ValueError, match='not enabled'):
            computer._get_ce_factor()


def test_dense_factor_memory(monkeypatch):
    # Du and Ning computes all seven components even for PGA alone.
    model = DuNing2021()
    assert dense_factor_bytes(model, 1025, 1) > 237 * 1024 ** 2
    assert dense_factor_bytes(model, 513, 2) > 59 * 1024 ** 2
    assert dense_factor_bytes(model, 205, 5) < 48 * 1024 ** 2

    # A singular matrix requires more workspace than ordinary Cholesky.
    computer = build_computer(regular_sites((1, 2)))
    monkeypatch.setattr(computer.within_event_model, 'covariance',
                        lambda *args: numpy.ones((10, 10)))
    computer.imts = [PGA(), SA(.3), SA(.5), SA(1.), SA(2.)]
    computer.M = len(computer.imts)
    budget = dense_factor_bytes(model, 2, computer.M)
    with pytest.raises(ValueError, match='Covariance repair'):
        computer._sampling_factor(budget)


def test_dense_event_budget():
    # A dense job does not need to reserve memory for the CE cache.
    computer = build_computer(regular_sites((2, 3)))
    computer.cmaker.oq.correlation_strategy = 'cholesky_decomposition'
    size = _dense_correlation_bytes(
        computer.within_event_model, computer.sites, computer.M)
    with mock.patch('openquake.hazardlib.calc.gmf._correlation_budget',
                    return_value=size):
        computer.event_grid = EventSamplingGrid(computer.sites)
        assert computer._get_ce_factor() is None


def test_cross_im_memory():
    # Same-site cross-IMT correlation factors one M by M matrix, independent
    # of the site count, instead of a dense joint field matrix.
    model = BakerJayaram2008()
    assert _dense_correlation_bytes(model, range(50_000), 4) == 3 * 4 ** 2 * 8


def irregular_computer(rows=5, columns=41):
    y, x = numpy.indices((rows, columns))
    lon = .01 * x.ravel()
    lon[0] += .0003
    sites = SiteCollection.from_points(lon, .01 * y.ravel())
    computer = build_computer(sites)
    computer.imts = [PGA(), SA(.3), SA(.5), SA(1.), SA(2.)]
    computer.M = len(computer.imts)
    return computer


@pytest.mark.parametrize('kriging', [False, True])
def test_irregular_fallback(kriging):
    # Both cases exceed the speed threshold, but dense Cholesky fits.
    if kriging:
        computer = irregular_computer(5, 16)
        computer.within_event_model = JayaramBaker2009(False)
        computer.imts = [PGA()] + [SA(i / 10) for i in range(1, 13)]
        computer.M = len(computer.imts)
        budget = 36 * 1024 ** 2
        reason = 'Local kriging'
    else:
        computer = irregular_computer()
        budget = 64 * 1024 ** 2
        reason = 'Building CE'
    with pytest.raises(EmbeddingError, match=reason):
        computer._build_ce_factor(budget)
    factor = computer._sampling_factor(budget)
    assert factor.input_size == computer.M * computer.N
    samples = factor.apply(numpy.ones((factor.input_size, 1)))
    assert numpy.isfinite(samples).all()
    with pytest.raises(ValueError, match='Dense sampling requires'):
        computer._sampling_factor(1024 ** 2)


def test_disallow_oversized_dense(monkeypatch):
    # Below the speed threshold but seven PC blocks won't fit for PGA.
    computer = irregular_computer(5, 200)
    computer.imts = [PGA()]
    computer.M = 1
    monkeypatch.setattr(computer.within_event_model, 'factor',
                        lambda *a, **kw: pytest.fail('oversized factor'))
    with pytest.raises(ValueError, match='Dense sampling requires'):
        computer._sampling_factor(64 * 1024 ** 2)


def test_one_field_fallback(monkeypatch):
    computer = irregular_computer()
    # A successful setup may still leave too little room for a single draw.
    def no_room(budget):
        raise EmbeddingError('one field')

    monkeypatch.setattr(computer, '_build_ce_factor',
                        lambda budget: SimpleNamespace(batch_size=no_room))
    assert computer._sampling_factor(64 * 1024 ** 2).input_size == 1025
    with pytest.raises(ValueError, match='one field.*Dense sampling'):
        computer._sampling_factor(1)


def test_irregular_lattice_fallback():
    computer = irregular_computer()
    computer.sites.array['lat'] += 85
    with pytest.raises(EmbeddingError, match='latitude'):
        computer._build_ce_factor(64 * 1024 ** 2)
    assert computer._sampling_factor(64 * 1024 ** 2).input_size == 1025


def test_invalid_model_no_fallback():
    computer = irregular_computer()
    computer.imts[-1] = SA(.6)
    with pytest.raises(ValueError, match='only published'):
        computer._sampling_factor(64 * 1024 ** 2)


def test_strip_zeros_explicit_event_indices():
    computer = SimpleNamespace(
        ctx=SimpleNamespace(sids=numpy.array([7, 3], dtype='uint32')),
        eid=numpy.array([51, 13, 91], dtype='uint32'),
        rlz=numpy.array([2, 1, 0], dtype='uint32'),
        gmv_fields=['gmv_0'],
        cmaker=SimpleNamespace(
            oq=SimpleNamespace(minimum_intensity={}, sec_imts=[])))
    gmvs = numpy.array([[[1., 0.]], [[2., 3.]]], dtype=F32)
    actual = GmfComputer.strip_zeros(
        computer, {'gmv': [gmvs]}, numpy.array([2, 0]))
    expected = pandas.DataFrame({
        'gmv_0': numpy.array([1., 2., 3.], dtype=F32),
        'eid': numpy.array([91, 91, 51], dtype='uint32'),
        'sid': numpy.array([7, 3, 3], dtype='uint32'),
        'rlz': numpy.array([0, 0, 2], dtype='uint32')},
        index=[0, 1, 3])
    pandas.testing.assert_frame_equal(actual, expected)


def test_irregular_scenario(monkeypatch):
    # Exercise CE on a small fixture, with the original site order and IDs.
    monkeypatch.setattr('openquake.hazardlib.calc.gmf.DENSE_DIMENSION', 0)
    computer = build_full_computer(num_events=3)
    computer.init_eid_rlz_sig_eps()
    computer.sites.array['lon'][1] += .002
    factor = computer._get_ce_factor()
    assert isinstance(factor, IrregularGridFactor)
    monkeypatch.setattr(computer, '_ce_batch_size', lambda factor: 1)
    small = pandas.concat(df for df, _, _ in computer.compute_all_batches())
    monkeypatch.setattr(computer, '_ce_batch_size', lambda factor: 3)
    large = pandas.concat(df for df, _, _ in computer.compute_all_batches())
    numpy.testing.assert_array_equal(
        small.sid, numpy.tile(computer.ctx.sids, 3))
    numpy.testing.assert_allclose(small, large, atol=1E-6)
    assert not numpy.array_equal(small.PGA[:6], small.PGA[6:12])


def test_coarse_event_window():
    # 5 km cells already cover the minimum extent in one rounded window.
    sites = regular_sites((24, 24), spacing=5_000)
    computer = build_computer(sites)
    computer.cmaker.oq.within_event_correlation_params = {}
    computer.event_grid = EventSamplingGrid(sites)
    factor = computer._get_ce_factor()
    assert factor.grid_shape == (WINDOW_STEP, WINDOW_STEP)
    assert factor.output_size == len(sites) * len(IMTS)


def test_event_fallback_budget(monkeypatch):
    # With a 40 MiB limit, the 32 MiB solve exceeds the 30 MiB left
    # after reserving the cache. With 64 MiB the same rupture fits.
    computer = irregular_computer()
    computer.cmaker.oq.within_event_correlation_params = {}
    for limit in (40, 64):
        monkeypatch.setattr('openquake.hazardlib.calc.gmf._correlation_budget',
                            lambda: limit * 1024 ** 2)
        computer.event_grid = EventSamplingGrid(computer.sites)
        if limit == 40:
            with pytest.raises(ValueError, match='budget is 31,457,280'):
                computer._get_ce_factor()
        else:
            assert computer._get_ce_factor().input_size == 1025


def test_event_fallback_per_rupture(monkeypatch):
    # Same task, model and budget. Only the first window is too wide.
    monkeypatch.setattr('openquake.hazardlib.calc.gmf._correlation_budget',
                        lambda: 256 * 1024 ** 2)
    sites = irregular_computer(5, 105).sites
    sites.extend([12., 13.], [12., 13.])
    grid = EventSamplingGrid(sites)

    def factor(sids):
        computer = build_computer(sites.filtered(sids))
        computer.cmaker.oq.within_event_correlation_params = {}
        computer.event_grid = grid
        return computer._get_ce_factor()

    wide = factor(numpy.arange(1, 526))
    assert wide.input_size == wide.output_size == 1050
    local = factor(numpy.arange(525))
    assert isinstance(local, IrregularGridFactor)
    assert local.output_size == 1050


def test_event_windows(monkeypatch):
    # Reuse the common lattice, but not the site mask or sampled fields.
    complete = regular_sites((40, 40))
    complete.array['lon'][0] += .001
    grid = EventSamplingGrid(complete)

    def computer_for(sids, seed):
        computer = build_computer(complete.filtered(sids), seed=seed)
        computer.cmaker.oq.within_event_correlation_params = {}
        computer.event_grid = grid
        return computer

    first = computer_for([1, 21, 100], 1)
    assert first._get_ce_factor().input_size == 6
    assert grid.layout is None
    monkeypatch.setattr('openquake.hazardlib.calc.gmf.DENSE_DIMENSION', 0)
    second = computer_for([1, 21, 100], 2)
    third = computer_for([21, 100, 101, 102], 3)
    a = second._get_ce_factor()
    b = third._get_ce_factor()
    assert a.grid is b.grid
    assert a.output_size == 6 and b.output_size == 8
    assert len(grid.kriging.weights) == 5
    x = second._draw_ce_eps(a, 1)
    y = third._draw_ce_eps(b, 1)
    assert not numpy.array_equal(x[:, 1:], y[:, :2])
