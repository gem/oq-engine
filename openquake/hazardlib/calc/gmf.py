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
Module :mod:`~openquake.hazardlib.calc.gmf` exports
:func:`ground_motion_fields`.
"""
import logging
from collections import OrderedDict
from dataclasses import replace

import numpy as np
import pandas
from scipy import special

from openquake.baselib import config
from openquake.baselib.general import AccumDict, humansize
from openquake.baselib.performance import Monitor, compile
from openquake.hazardlib.const import StdDev
from openquake.hazardlib.source.rupture import EBRupture, get_eid_rlz
from openquake.hazardlib.correlation_models.cross_imt.no_cross_correlation \
    import NoCrossCorrelation
from openquake.hazardlib.correlation_models.base import (
    CorrelationContext, CrossIMTCorrelationModel, ResidualComponent,
    SpatialCorrelationModel)
from openquake.hazardlib.correlation_models.circulant_embedding import (
    CE_FAILURES, CirculantEmbeddingFactor, FLOAT64_BYTES, RegularGridLayout)
from openquake.hazardlib.correlation_models.local_kriging import (
    DEFAULT_ORDER, IrregularGridFactor, KrigingCache, LocalKrigingFactor)
from openquake.hazardlib.contexts import ContextMaker
from openquake.hazardlib.contexts.maker import FarAwayRupture
from openquake.hazardlib.imt import from_string

U8 = np.uint8
U16 = np.uint16
U32 = np.uint32
I64 = np.int64
F32 = np.float32
TRUNCATION_THRESHOLD = 1E-9
# For small irregular subsets a single dense solve is cheaper than an FFT
# with the padding needed by the long-range Du-Ning components.
DENSE_DIMENSION = 1024
# Round event windows to multiples of this many cells for FFT reuse.
WINDOW_STEP = 64
# Validation and Cholesky need fewer arrays than covariance repair,
# which also holds a normalized copy, eigenvectors and LAPACK workspace.
DENSE_ARRAYS = 4
REPAIR_ARRAYS = 8


def dense_factor_bytes(model, num_sites, num_imts, repair=False):
    """Estimate the peak for a joint factor on just the selected sites."""
    dimension = num_sites * num_imts
    # The model's site-pair intermediates need not scale with the IMTs.
    covariance = model.DENSE_SITE_ARRAYS * num_sites ** 2 + dimension ** 2
    arrays = REPAIR_ARRAYS if repair else DENSE_ARRAYS
    return max(covariance, arrays * dimension ** 2) * FLOAT64_BYTES


class _DenseSubset:
    # Normalize before applying site-specific phi, just as for CE.
    def __init__(self, computer, budget):
        self.input_size = self.output_size = computer.M * computer.N
        model = computer.within_event_model
        repair = dense_factor_bytes(model, computer.N, computer.M, True)
        try:
            self.factor = model.factor(
                computer.sites, computer.imts, ResidualComponent.WITHIN_EVENT,
                computer.correlation_context, ensure_psd=repair <= budget)
        except np.linalg.LinAlgError as exc:
            if repair <= budget:
                raise
            raise ValueError(
                f'Covariance repair requires {repair:,} bytes but the '
                f'correlation budget is {budget:,} bytes') from exc

    def batch_size(self, memory_budget):
        available = memory_budget - self.factor.lower_triangle.nbytes
        return max(1, available // (24 * self.input_size))

    def apply(self, samples):
        return self.factor.apply(samples)


class EventSamplingGrid:
    """Task-local lattice and factors, shared by a worker's ruptures."""

    def __init__(self, sites):
        self.sites = sites
        self.key = None
        self.layout = None
        self.grids = OrderedDict()
        # Reserve a quarter for reuse, split between FFTs and kriging.
        self.budget = _correlation_budget() // 4

    def _project(self):
        # Only coordinates and cell indices span the complete site model.
        try:
            layout = RegularGridLayout.from_sites(self.sites)
        except ValueError:
            layout, points = RegularGridLayout.covering(
                self.sites, margin=DEFAULT_ORDER)
            regular = False
        else:
            points = np.column_stack(np.divmod(
                layout.site_indices, layout.grid_shape[1]))
            regular = True
        order = np.argsort(self.sites.sids)
        sids = self.sites.sids[order]
        # Publish only a complete projection. A later rupture may retry.
        self.order, self.sids = order, sids
        self.layout, self.points, self.regular = layout, points, regular

    def _configure(self, computer):
        model = computer.within_event_model
        params = computer.cmaker.oq.within_event_correlation_params
        context = computer.correlation_context
        if model.RUPTURE_INDEPENDENT:
            context = None
        key = (type(model), repr(params), tuple(computer.imts), context)
        if self.key != key:
            self.grids.clear()
            self.remaining = self.budget // 2
            self.kriging = KrigingCache(self.budget // 2)
            self.key = key

    def factor(self, computer, budget):
        """Restrict the common lattice to the current rupture's sites."""
        if self.layout is None:
            self._project()
        self._configure(computer)
        sids = computer.sites.sids
        indices = self.order[np.searchsorted(self.sids, sids)]
        layout, points = self.layout.window(
            self.points[indices], 0 if self.regular else DEFAULT_ORDER,
            step=WINDOW_STEP)
        # Windows smaller than the minimum embedding share one FFT size.
        # An extent of n cells needs at least 2 * (n - 1) FFT cells.
        shape = tuple(max(n, (lower + 1) // 2 + 1) for n, lower in
                      zip(layout.grid_shape, layout.min_embedding))
        layout = replace(layout, grid_shape=shape)
        if self.regular:
            grid = self._grid(computer, layout, budget)
            cells = np.ravel_multi_index(points.T, layout.grid_shape)
            return replace(grid, site_indices=cells)

        local = LocalKrigingFactor.from_points(
            computer.within_event_model, computer.imts, layout, points,
            component=ResidualComponent.WITHIN_EVENT,
            context=computer.correlation_context, memory_budget=budget,
            cache=self.kriging, sids=sids)
        grid = self._grid(computer, layout, budget - local.nbytes)
        return IrregularGridFactor(grid, local)

    def _grid(self, computer, layout, budget):
        # Round the FFT dimensions up for reuse, never the site coordinates.
        shape = layout.grid_shape
        if shape in self.grids:
            self.grids.move_to_end(shape)
            return self.grids[shape]
        grid = CirculantEmbeddingFactor.build(
            computer.within_event_model, computer.imts, shape,
            layout.spacing, ResidualComponent.WITHIN_EVENT,
            computer.correlation_context, memory_budget=budget,
            min_embedding=layout.min_embedding)
        size = grid.spectral_root.nbytes + grid.site_indices.nbytes
        if size <= self.budget // 2:
            while size > self.remaining:
                _, oldest = self.grids.popitem(last=False)
                self.remaining += (oldest.spectral_root.nbytes +
                                   oldest.site_indices.nbytes)
            self.grids[shape] = grid
            self.remaining -= size
        return grid


def _correlation_budget():
    """Return the configured per-worker correlation workspace budget."""
    return int(float(config.memory.correlated_gmf_gb) * 1024 ** 3)


def _dense_correlation_bytes(model, sites, num_imts):
    """Estimate peak bytes required by the existing dense factorization."""
    if isinstance(model, CrossIMTCorrelationModel):
        return 3 * num_imts ** 2 * 8
    if isinstance(model, SpatialCorrelationModel):
        num_sites = len(sites.complete)
        matrices = num_imts + 2
        return matrices * num_sites ** 2 * 8
    return dense_factor_bytes(model, len(sites), num_imts, repair=True)


def _site_positions(complete, selected):
    """Return positions of selected site IDs in the complete collection."""
    complete_sids = np.asarray(complete.sids)
    selected_sids = np.asarray(selected.sids)
    order = np.argsort(complete_sids)
    sorted_sids = complete_sids[order]
    positions = np.searchsorted(sorted_sids, selected_sids)
    if (np.any(positions == len(sorted_sids)) or
            np.any(sorted_sids[positions] != selected_sids)):
        raise ValueError('Affected sites are absent from the complete grid')
    return order[positions]


def _ce_layout(sites):
    """Fit the complete grid, falling back to the affected sites."""
    complete = sites.complete
    try:
        return complete, RegularGridLayout.from_sites(complete)
    except ValueError as complete_error:
        if sites is complete:
            raise
        layout = RegularGridLayout.from_sites(sites)
        logging.warning(
            'Using %d affected sites for circulant embedding because the '
            'complete collection of %d sites cannot be used: %s',
            len(sites), len(complete), complete_error)
        return sites, layout


def _truncated_normals(shape, level, rng):
    """Draw truncated standard normals with one in-place work array."""
    samples = rng.random(shape)
    lower = special.ndtr(-level)
    samples *= special.ndtr(level) - lower
    samples += lower
    special.ndtri(samples, out=samples)
    return samples


class CorrelationButNoInterIntraStdDevs(Exception):
    def __init__(self, corr, gsim):
        self.corr = corr
        self.gsim = gsim

    def __str__(self):
        return '''\
You cannot use the correlation model %s with the GSIM %s, \
that defines only the total standard deviation. If you want to use a \
correlation model you have to select a GMPE that provides the inter and \
intra event standard deviations.''' % (
            self.corr.__class__.__name__, self.gsim.__class__.__name__)


@compile(["(float32[:,:], boolean)",
          "(float32[:], boolean)",
          "(float64, boolean)"])
def exp(vals, notMMI):
    """
    Exponentiate the values unless the IMT is MMI
    """
    if notMMI:
        return np.exp(vals)
    return vals


@compile("(float32[:,:,:],float32[:,:],float64[:],float64[:],int64)")
def set_max_min(array, mean, max_iml, min_iml, mmi_index):
    N, M, E = array.shape

    # manage max_iml
    for m in range(M):
        iml = max_iml[m]
        for n in range(N):
            # capping the gmv at the median value if val > max_iml[m]
            maxval = exp(mean[m, n], m != mmi_index)
            for e in range(E):
                val = array[n, m, e]
                if val > iml:
                    array[n, m, e] = maxval

    # manage min_iml
    for n in range(N):
        for e in range(E):
            # set to zero only if all IMTs are below the thresholds
            if (array[n, :, e] < min_iml).all():
                array[n, :, e] = 0


@compile("(uint32[:],uint32[:],uint32[:],uint32[:])")
def build_eid_sid_rlz(allrlzs, sids, eids, rlzs):
    eid_sid_rlz = np.zeros((3, len(sids) * len(eids)), U32)
    idx = 0
    for rlz in allrlzs:
        for eid in eids[rlzs == rlz]:
            for sid in sids:
                eid_sid_rlz[0, idx] = eid
                eid_sid_rlz[1, idx] = sid
                eid_sid_rlz[2, idx] = rlz
                idx += 1
    return eid_sid_rlz


def calc_gmf_simplified(ebrupture, sitecol, cmaker):
    """
    A simplified version of the GmfComputer for event based calculations.
    Used only for pedagogical purposes. Here is an example of usage:

    from unittest.mock import Mock
    import numpy
    from openquake.hazardlib import valid, contexts, site, geo
    from openquake.hazardlib.source.rupture import EBRupture, build_planar
    from openquake.hazardlib.calc.gmf import calc_gmf_simplified, GmfComputer

    imts = ['PGA']
    rlzs = np.arange(3, dtype=np.uint32)
    rlzs_by_gsim = {valid.gsim('BooreAtkinson2008'): rlzs}
    lons = [0., 0.]
    lats = [0., 1.]
    siteparams = Mock(reference_vs30_value=760.)
    sitecol = site.SiteCollection.from_points(lons, lats, sitemodel=siteparams)
    hypo = geo.point.Point(0, .5, 20)
    rup = build_planar(hypo, mag=7., rake=0.)
    cmaker = contexts.simple_cmaker(rlzs_by_gsim, imts, truncation_level=3.)
    ebr = EBRupture(rup, 0, 0, n_occ=2, id=1)
    ebr.seed = 42
    print(cmaker)
    print(sitecol.array)
    print(ebr)

    gmfa = calc_gmf_simplified(ebr, sitecol, cmaker)
    print(gmfa) # numbers considering the full site collection
    sites = site.SiteCollection.from_points([0], [1], sitemodel=siteparams)
    gmfa = calc_gmf_simplified(ebr, sites, cmaker)
    print(gmfa)  # different numbers considering half of the site collection
    """
    N = len(sitecol)
    M = len(cmaker.imtls)
    [ctx] = cmaker.get_ctxs([ebrupture.rupture], sitecol)
    mean, _sig, tau, phi = cmaker.get_mean_stds([ctx])  # shapes (G, M, N)
    rlzs = np.concatenate(list(cmaker.gsims.values()))
    _eid, rlz = get_eid_rlz(vars(ebrupture), rlzs, False)
    rng = np.random.default_rng(ebrupture.seed)
    between_correl = NoCrossCorrelation(cmaker.truncation_level_between)
    level = cmaker.truncation_level_within
    gmfs = []
    for g, (gs, rlzs) in enumerate(cmaker.gsims.items()):
        idxs, = np.where(np.isin(rlz, rlzs))
        E = len(idxs)
        # build arrays of random numbers of shape (M, N, E) and (M, E)
        within_eps = [_truncated_normals((N, E), level, rng).astype(F32)
                      for _ in range(M)]
        eps = np.zeros((E, M), F32)
        eps[idxs] = between_correl.get_inter_eps(cmaker.imtls, E, rng).T
        gmf = np.zeros((M, N, E))
        for m, imt in enumerate(cmaker.imtls):
            within_res = phi[g, m, :, None] * within_eps  # shape (N, E)
            between_res = tau[g, m, :, None] * eps[idxs, m]  # shape (N, E)
            gmf[m] = np.exp(mean[g, m, :, None] + within_res + between_res)
        gmfs.append(gmf)
    return np.concatenate(gmfs)  # shape (M, N, E)


class GmfComputer(object):
    """
    Given an earthquake rupture, the GmfComputer computes
    ground shaking over a set of sites, by randomly sampling a ground
    shaking intensity model.

    :param rupture:
        EBRupture to calculate ground motion fields radiated from.

    :param :class:`openquake.hazardlib.site.SiteCollection` sitecol:
        a complete SiteCollection

    :param cmaker:
        a :class:`openquake.hazardlib.gsim.base.ContextMaker` instance

    :param within_event_model:
        Instance of a within-event correlation model object. See
        :mod:`openquake.hazardlib.correlation_models`. Can be ``None``, in which
        case non-correlated ground motion fields are calculated.
        Correlation model is not used if ``truncation_level`` is zero.

    :param between_event_model:
        Instance of a between-event correlation model object. See
        :mod:`openquake.hazardlib.correlation_models`. Can be ``None``, in which
        case non-cross-correlated ground motion fields are calculated.

    :param amplifier:
        None or an instance of Amplifier

    :param sec_perils:
        Tuple of secondary perils. See
        :mod:`openquake.hazardlib.sep`. Can be ``None``, in which
        case no secondary perils need to be evaluated.
    """
    mtp_dt = np.dtype([('rup_id', I64), ('site_id', U32),
                          ('gsim_id', U16), ('imt_id', U8),
                          ('mea', F32), ('tau', F32), ('phi', F32)])

    # The GmfComputer is called from the OpenQuake Engine. In that case
    # the rupture is an EBRupture instance containing a
    # :class:`openquake.hazardlib.source.rupture.Rupture` instance as an
    # attribute. Then the `.compute(gsim, num_events, ms)` method is called and
    # a matrix of size (M, N, E) is returned, where M is the number of
    # IMTs, N the number of affected sites and E the number of events. The
    # seed is extracted from the underlying rupture.
    def __init__(self, rupture, sitecol, cmaker, within_event_model=None,
                 between_event_model=None, amplifier=None, sec_perils=(),
                 **legacy):
        if 'correlation_model' in legacy:
            if within_event_model is not None:
                raise TypeError('Pass only within_event_model')
            within_event_model = legacy.pop('correlation_model')
        if 'cross_correl' in legacy:
            if between_event_model is not None:
                raise TypeError('Pass only between_event_model')
            between_event_model = legacy.pop('cross_correl')
        if legacy:
            raise TypeError('Unknown arguments: %s' % sorted(legacy))
        if len(sitecol) == 0:
            raise ValueError('No sites')
        elif len(cmaker.imtls) == 0:
            raise ValueError('No IMTs')
        elif len(cmaker.gsims) == 0:
            raise ValueError('No GSIMs')
        self.cmaker = cmaker
        self.imts = [from_string(imt) for imt in cmaker.imtls]
        self.cmaker = cmaker
        self.gsims = sorted(cmaker.gsims)
        self.within_event_model = within_event_model
        self.amplifier = amplifier
        self.sec_perils = sec_perils
        self.ebrupture = rupture
        self.rup_id = rupture.id
        self.seed = rupture.seed
        rupture = rupture.rupture  # the underlying rupture
        ctxs = list(cmaker.get_ctxs([rupture], sitecol))
        if not ctxs:
            raise FarAwayRupture
        [self.ctx] = ctxs
        self.N = len(self.ctx)
        if within_event_model:  # store the filtered sitecol
            self.sites = sitecol.select_sids(self.ctx.sids)
            within_event_model.validate_imts(self.imts)
        self.between_event_model = between_event_model or NoCrossCorrelation(
            cmaker.truncation_level_between)
        self.between_event_model.validate_imts(self.imts)
        self.correlation_context = CorrelationContext(
            mag=rupture.mag, rake=getattr(rupture, 'rake', None),
            trt=cmaker.trt)
        self._within_event_factor = None
        self._ce_factor = None
        self._ce_checked = False
        self.mea_tau_phi = []
        self.gmv_fields = [str(imt) for imt in cmaker.imts]
        self.mmi_index = -1
        for m, imt in enumerate(cmaker.imtls):
            if imt == 'MMI':
                self.mmi_index = m

    @property
    def correlation_model(self):
        """Compatibility alias for :attr:`within_event_model`."""
        return self.within_event_model

    @correlation_model.setter
    def correlation_model(self, model):
        self.within_event_model = model

    @property
    def cross_correl(self):
        """Compatibility alias for :attr:`between_event_model`."""
        return self.between_event_model

    @cross_correl.setter
    def cross_correl(self, model):
        self.between_event_model = model

    def init_eid_rlz_sig_eps(self):
        """
        Initialize the attributes eid, rlz, sig, eps with shapes E, E, EM, EM
        """
        self.rng = np.random.default_rng(self.seed)
        self.rlzs = np.concatenate(list(self.cmaker.gsims.values()))
        self.eid, self.rlz = get_eid_rlz(
            vars(self.ebrupture), self.rlzs, self.cmaker.scenario)
        self.E = E = len(self.eid)
        self.M = M = len(self.gmv_fields)
        self.sig = np.zeros((E, M), F32)  # same for all events
        self.between_eps = np.zeros((E, M), F32)  # not the same

    def build_sig_eps(self, se_dt, event_indices=None):
        """
        :returns: a structured array of size E with fields
                  (eid, rlz_id, sig_inter_IMT, eps_inter_IMT)
        """
        if event_indices is None:
            event_indices = np.arange(self.E)
        sig_eps = np.zeros(len(event_indices), se_dt)
        sig_eps['eid'] = self.eid[event_indices]
        sig_eps['rlz_id'] = self.rlz[event_indices]
        for m, imt in enumerate(self.cmaker.imtls):
            sig_eps[f'sig_inter_{imt}'] = self.sig[event_indices, m]
            sig_eps[f'eps_inter_{imt}'] = \
                self.between_eps[event_indices, m]
        return sig_eps

    def update(self, data, array, rlzs, mean, max_iml=None,
               event_indices=None):
        """
        Updates the data dictionary with the values coming from the array
        of GMVs. Also indirectly updates the arrays .sig and .eps.
        """
        min_iml = self.cmaker.min_iml
        mag = self.ebrupture.rupture.mag
        if max_iml is None:
            max_iml = np.full(self.M, np.inf, float)

        set_max_min(array, mean, max_iml, min_iml, self.mmi_index)
        data['gmv'].append(array)

        if self.sec_perils and event_indices is not None:
            for e in range(len(event_indices)):
                gmfa = array[:, :, e].T  # shape (M, N)
                self._update_secondary(data, gmfa, mag)
        elif self.sec_perils:
            n = 0
            for rlz in rlzs:
                eids = self.eid[self.rlz == rlz]
                E = len(eids)
                for e, _eid in enumerate(eids):
                    gmfa = array[:, :, n + e].T  # shape (M, N)
                    self._update_secondary(data, gmfa, mag)
                n += E

    def _update_secondary(self, data, gmfa, mag):
        """Append secondary-peril outputs for one event."""
        for sp in self.sec_perils:
            outputs = sp.compute(mag, zip(self.imts, gmfa), self.ctx)
            for outkey, outarr in zip(sp.outputs, outputs):
                key = f'{sp.__class__.__name__}_{outkey}'
                if outkey == 'Disp':
                    # Catarina says to ignore small displacements
                    outarr[outarr < 1e-4] = 0
                data[key].append(outarr)

    def strip_zeros(self, data, event_indices=None):
        """
        :returns: a DataFrame with the nonzero GMVs
        """
        # building an array of shape (3, NE)
        if event_indices is None:
            eid_sid_rlz = build_eid_sid_rlz(
                self.rlzs, self.ctx.sids, self.eid, self.rlz)
        else:
            num_sites = len(self.ctx.sids)
            eids = self.eid[event_indices]
            rlzs = self.rlz[event_indices]
            eid_sid_rlz = np.empty((3, len(eids), num_sites), U32)
            eid_sid_rlz[0] = eids[:, None]
            eid_sid_rlz[1] = self.ctx.sids
            eid_sid_rlz[2] = rlzs[:, None]
            eid_sid_rlz = eid_sid_rlz.reshape(3, -1)

        for key, val in sorted(data.items()):
            data[key] = np.concatenate(data[key], axis=-1, dtype=F32)
        gmv = data.pop('gmv')  # shape (N, M, E)
        ok = gmv.sum(axis=1).T.reshape(-1) > 0
        for m, gmv_field in enumerate(self.gmv_fields):
            data[gmv_field] = gmv[:, m].T.reshape(-1)

        # build dataframe
        df = pandas.DataFrame(data)
        df['eid'] = eid_sid_rlz[0]
        df['sid'] = eid_sid_rlz[1]
        df['rlz'] = eid_sid_rlz[2]

        # remove the rows with all zero values
        df = df[ok]

        # remove the rows with low intensity secondary perils to save
        # storage space (i.e. the computed seismic risk will be wrong)
        minimum = self.cmaker.oq.minimum_intensity
        for sec_imt in self.cmaker.oq.sec_imts:
            _col, imt = sec_imt.split('_')
            if imt in minimum:
                df = df[df[sec_imt] >= minimum[imt]]
        return df
    
    @staticmethod
    def get_symmetric_bounds(cov_matrix, level):
        """
        Calculates the lower and upper bound vectors for symmetric truncation
        based on the marginal standard deviations of the covariance matrix.
        """
        # Extract marginal standard deviations from the diagonal
        sigmas = np.sqrt(np.diag(cov_matrix))
        upper = level * sigmas
        return -upper, upper

    @property
    def tlb(self):
        return self.cmaker.truncation_level_between

    @property
    def tlw(self):
        return self.cmaker.truncation_level_within

    def compute_all(self, MNE=None, cmon=Monitor(), umon=Monitor()):
        """
        :returns: DataFrame with fields eid, rlz, sid, gmv_X, ...
        """
        max_iml = self.cmaker.oq.get_max_iml()
        self.init_eid_rlz_sig_eps()
        data = AccumDict(accum=[])
        conditioned = MNE is not None
        for g, (gs, rlzs) in enumerate(self.cmaker.gsims.items()):
            if not conditioned:
                with self.cmaker.gmf_mon:
                    mean_stds = self.cmaker.get_4MN([self.ctx], gs).astype(F32)
            gs.idx = self.cmaker.gsim_idx[g]
            idxs, = np.where(np.isin(self.rlz, rlzs))
            E = len(idxs)
            if E == 0:  # crucial for performance
                continue
            with cmon:
                E = len(idxs)
                result = np.zeros((len(self.imts), len(self.ctx.sids), E), F32)
                # arrays of random numbers of shape (M, N, E) and (M, E)
                within_eps = self._draw_within_eps(
                    E, correlate=not conditioned)
                # between_eps are used in _compute
                if self.tlb <= TRUNCATION_THRESHOLD:
                    self.between_eps[idxs] = 0.
                else:
                    self.between_eps[idxs] = \
                        self.between_event_model.get_inter_eps(
                            self.imts, E, self.rng).T
                mean = []
                for m, imt in enumerate(self.imts):
                    if conditioned:
                        result[m] = exp(MNE[g][m, :, :E], imt != 'MMI')
                        if self.amplifier:
                            self.amplifier.amplify_gmfs(
                                self.ctx.ampcode, result, m, imt, self.rng)
                        mean.append(MNE[g][m, :, E])
                    else:
                        ms = mean_stds[:, m]
                        mean.append(ms[0])
                        self._compute_update(
                            result, m, imt, gs, ms, idxs, within_eps)
            with umon:
                result = result.transpose(1, 0, 2)  # shape (N, M, E)
                self.update(data, result, rlzs, np.array(mean), max_iml)
        with umon:
            return self.strip_zeros(data)

    def tabulate_conditioned(self, fields, mean, g, indices, rng=None):
        """Convert one batch of conditioned log fields to a GMF table."""
        if rng is None:
            rng = self.rng
        gsim, rlzs = list(self.cmaker.gsims.items())[g]
        gsim.idx = self.cmaker.gsim_idx[g]
        num_events = len(indices)
        expected = (self.M, self.N, num_events)
        if fields.shape != expected:
            raise ValueError(
                f'Expected conditioned fields with shape {expected}, got '
                f'{fields.shape}')

        result = np.empty(expected, dtype=F32)
        for m, imt in enumerate(self.imts):
            result[m] = (np.exp(fields[m]) if imt.string != 'MMI'
                         else fields[m])
            if self.amplifier:
                self.amplifier.amplify_gmfs(
                    self.ctx.ampcode, result, m, imt, rng)
        data = AccumDict(accum=[])
        self.update(
            data, result.transpose(1, 0, 2), rlzs,
            np.asarray(mean, dtype=F32),
            self.cmaker.oq.get_max_iml(), indices)
        return self.strip_zeros(data, indices)

    def compute_all_batches(self, cmon=Monitor(), umon=Monitor()):
        """Yield bounded GMF tables and their global event indices."""
        self.init_eid_rlz_sig_eps()
        if (self.within_event_model is not None and
                self.tlw > TRUNCATION_THRESHOLD):
            factor = self._get_ce_factor()
        else:
            factor = None
        if factor is None:
            indices = np.arange(self.E)
            yield self.compute_all(None, cmon, umon), indices, True
            return
        yield from self._compute_ce_batches(factor, cmon, umon)

    def _compute_ce_batches(self, factor, cmon, umon):
        """Yield unconditioned CE fields without forming the full cube."""
        max_iml = self.cmaker.oq.get_max_iml()
        batch_size = self._ce_batch_size(factor)
        streams = np.random.SeedSequence(self.seed).spawn(3)
        within_rng, between_rng, amplifier_rng = (
            np.random.default_rng(stream) for stream in streams)
        batches = []
        for g, (gs, rlzs) in enumerate(self.cmaker.gsims.items()):
            idxs, = np.where(np.isin(self.rlz, rlzs))
            if not len(idxs):
                continue
            if self.tlb > TRUNCATION_THRESHOLD:
                self.between_eps[idxs] = \
                    self.between_event_model.get_inter_eps(
                        self.imts, len(idxs), between_rng).T
            for start in range(0, len(idxs), batch_size):
                batches.append((g, gs, rlzs,
                                idxs[start:start + batch_size]))
        logging.info(
            'Streaming %d correlated fields in %d batches of at most %d',
            self.E, len(batches), batch_size)

        recorded_gsims = set()
        mean_stds_by_gsim = {}
        for number, (g, gs, rlzs, idxs) in enumerate(batches, 1):
            if g not in mean_stds_by_gsim:
                with self.cmaker.gmf_mon:
                    mean_stds_by_gsim[g] = self.cmaker.get_4MN(
                        [self.ctx], gs).astype(F32)
            gs.idx = self.cmaker.gsim_idx[g]
            record_stats = g not in recorded_gsims
            df = self._compute_ce_batch(
                factor, gs, rlzs, mean_stds_by_gsim[g], idxs, max_iml,
                within_rng, amplifier_rng, record_stats,
                cmon, umon)
            recorded_gsims.add(g)
            yield df, idxs, number == len(batches)

    event_grid = None

    def _workspace(self):
        # Reserve cache capacity even while building a new factor.
        return _correlation_budget() - (
            self.event_grid.budget if self.event_grid is not None else 0)

    def _ce_batch_size(self, factor):
        """Bound a batch by both FFT workspace and returned GMF rows."""
        fft_events = factor.batch_size(self._workspace())
        max_rows = int(config.memory.max_gmvs_chunk)
        output_events = max(1, max_rows // self.N)
        return min(fft_events, output_events)

    def _compute_ce_batch(self, factor, gs, rlzs, mean_stds, idxs,
                          max_iml, within_rng, amplifier_rng, record_stats,
                          cmon, umon):
        """Compute and tabulate one bounded group of CE realizations."""
        num_events = len(idxs)
        data = AccumDict(accum=[])
        with cmon:
            result = np.zeros((self.M, self.N, num_events), F32)
            within_eps = self._draw_ce_eps(
                factor, num_events, within_rng)
            mean = []
            for m, imt in enumerate(self.imts):
                ms = mean_stds[:, m]
                mean.append(ms[0])
                self._compute_update(
                    result, m, imt, gs, ms, idxs, within_eps,
                    amplifier_rng, record_stats)
        with umon:
            result = result.transpose(1, 0, 2)
            self.update(
                data, result, rlzs, np.array(mean), max_iml, idxs)
            return self.strip_zeros(data, idxs)

    def _get_ce_factor(self):
        # Keep the existing dense strategy and unsupported models unchanged.
        if self._ce_checked:
            return self._ce_factor
        model = self.within_event_model
        if (model.SUPPORTS_CIRCULANT_EMBEDDING and
                self.cmaker.oq.correlation_strategy == 'circulant_embedding'):
            self._ce_factor = self._sampling_factor(self._workspace())
        else:
            dense_bytes = _dense_correlation_bytes(model, self.sites, self.M)
            if dense_bytes > _correlation_budget():
                raise ValueError(
                    f'{model.__class__.__name__} is not enabled for '
                    f'circulant embedding; its dense factorization '
                    f'requires about {humansize(dense_bytes)}')
        self._ce_checked = True
        return self._ce_factor

    def _sampling_factor(self, budget):
        # Decide before drawing any fields. Leave the exception handler
        # first so its traceback cannot retain FFT or kriging work arrays.
        try:
            factor = self._build_ce_factor(budget)
            if factor is not None:
                factor.batch_size(budget)
                return factor
        except CE_FAILURES as exc:
            reason = str(exc)
        else:
            return _DenseSubset(self, budget)
        factor = None  # batch_size may have failed with a live factor
        return self._dense_fallback(budget, reason)

    def _dense_fallback(self, budget, reason):
        # The speed threshold does not apply when the embedding fails.
        required = dense_factor_bytes(self.within_event_model, self.N, self.M)
        if required > budget:
            raise ValueError(
                f'Cannot build the embedding ({reason}). Dense sampling '
                f'requires {required:,} bytes but the correlation budget '
                f'is {budget:,} bytes')
        logging.warning('Falling back to dense correlation: %s', reason)
        return _DenseSubset(self, budget)

    def _build_ce_factor(self, budget):
        # Return None to select dense sampling for a small subset.
        # Preserve direct sampling of an existing lattice, including holes.
        model = self.within_event_model
        component = ResidualComponent.WITHIN_EVENT
        context = self.correlation_context
        dimension = self.N * self.M
        dense_bytes = dense_factor_bytes(model, self.N, self.M)
        small = dimension <= DENSE_DIMENSION and dense_bytes <= budget
        if self.event_grid is not None:
            if small:
                return None
            return self.event_grid.factor(self, budget)
        try:
            complete, layout = _ce_layout(self.sites)
        except ValueError:
            if small:
                return None
            layout, points = RegularGridLayout.covering(
                self.sites, margin=DEFAULT_ORDER)
            local = LocalKrigingFactor.from_points(
                model, self.imts, layout, points, component=component,
                context=context, memory_budget=budget)
            grid = CirculantEmbeddingFactor.build(
                model, self.imts, layout.grid_shape, layout.spacing,
                component, context, memory_budget=budget - local.nbytes,
                min_embedding=layout.min_embedding)
            return IrregularGridFactor(grid, local)

        positions = _site_positions(complete, self.sites)
        site_indices = layout.site_indices[positions]
        factor = CirculantEmbeddingFactor.build(
            model, self.imts, layout.grid_shape, layout.spacing,
            component, context, site_indices, memory_budget=budget)
        logging.info(
            'Using circulant embedding for %s: grid=%sx%s, '
            'occupancy=%.1f%%, embedding=%sx%s, factor=%s',
            model.__class__.__name__, *layout.grid_shape,
            100 * layout.occupancy, *factor.embedded_shape,
            humansize(factor.spectral_root.nbytes))
        return factor

    def _draw_ce_eps(self, factor, num_events, rng=None):
        """Draw correlated residual fields in bounded FFT batches."""
        if rng is None:
            rng = self.rng
        batch_size = min(
            num_events, factor.batch_size(self._workspace()))
        correlated = np.empty(
            (factor.output_size, num_events), dtype=F32)
        for start in range(0, num_events, batch_size):
            stop = min(start + batch_size, num_events)
            samples = _truncated_normals(
                (stop - start, factor.input_size), self.tlw, rng)
            correlated[:, start:stop] = factor.apply(samples.T)
        return correlated.reshape(self.M, self.N, num_events)

    def _draw_within_eps(self, num_events, correlate=True):
        if self.tlw <= TRUNCATION_THRESHOLD:
            return np.zeros((self.M, self.N, num_events), F32)
        model = self.within_event_model
        if correlate and model is not None:
            factor = self._get_ce_factor()
            if factor is not None:
                return self._draw_ce_eps(factor, num_events)
        # drawn in place, since scipy.stats.truncnorm.rvs would need ~25
        # times the memory of the samples
        samples = np.asarray([
            _truncated_normals((self.N, num_events), self.tlw,
                               self.rng).astype(F32)
            for _ in range(self.M)])
        if (not correlate or model is None or
                isinstance(model, SpatialCorrelationModel)):
            return samples
        if self._within_event_factor is None:
            self._within_event_factor = model.factor(
                self.sites, self.imts, ResidualComponent.WITHIN_EVENT,
                self.correlation_context)
        flattened = samples.reshape(-1, num_events)
        correlated = self._within_event_factor.apply(flattened)
        return correlated.reshape(samples.shape).astype(F32)

    def _compute_update(self, result, m, imt, gs, ms, idxs, within_eps,
                        rng=None, record_stats=True):
        try:
            result[m] = self._compute(
                ms, m, imt, gs, within_eps[m], idxs, record_stats)
        except Exception as exc:
            if exc.__class__ is RuntimeError:
                msg = str(exc)
            else:
                msg = f'{exc.__class__.__name__}:{exc}'
            raise RuntimeError(
                '(%s, %s): %s' % (gs, imt, msg)
            ).with_traceback(exc.__traceback__)
        if self.amplifier:
            self.amplifier.amplify_gmfs(
                self.ctx.ampcode, result, m, imt,
                self.rng if rng is None else rng)

    def _compute(self, mean_stds, m, imt, gsim, within_eps, idxs,
                 record_stats=True):
        # regular case, sets self.sig, returns gmf
        im = imt.string
        mean, sig, tau, phi = mean_stds  # shapes N
        if self.cmaker.oq.mea_tau_phi and record_stats:
            min_iml = self.cmaker.min_iml[m]
            gmv = np.exp(mean)
            for s, sid in enumerate(self.ctx.sids):
                if gmv[s] > min_iml:
                    self.mea_tau_phi.append(
                        (self.rup_id, sid, gsim.idx, m,
                         mean[s], tau[s], phi[s]))

        if (self.tlw <= TRUNCATION_THRESHOLD and
                self.tlb <= TRUNCATION_THRESHOLD):
            # for zero between/within truncation there is only mean, no stds
            gmf = exp(mean, im != 'MMI')[:, np.newaxis].repeat(
                len(idxs), axis=1)
        elif gsim.DEFINED_FOR_STANDARD_DEVIATION_TYPES == {StdDev.TOTAL}:
            # If the GSIM provides only total standard deviation, we need
            # to compute mean and total standard deviation at the sites
            # of interest.
            # In this case, we also assume no correlation model is used.
            if self.within_event_model:
                raise CorrelationButNoInterIntraStdDevs(
                    self.within_event_model, gsim)
            gmf = exp(mean[:, np.newaxis] + sig[:, np.newaxis] * within_eps,
                      im != 'MMI')
            self.sig[idxs, m] = np.nan
        else:
            # NB: [:, newaxis] is used to implement multiplication by row;
            # for instance, if  a = [1 2], b = [[1 2] [3 4]], then
            # a[:, newaxis] * b = [[1 2] [6 8]] which is the expected result;
            # otherwise one would get multiplication by column [[1 4] [3 8]]
            within_res = phi[:, np.newaxis] * within_eps  # shape (N, E)
            if (isinstance(
                    self.within_event_model, SpatialCorrelationModel) and
                    self._ce_factor is None):
                within_res = self.within_event_model.apply_correlation(
                    self.sites, imt, within_res, phi).astype(F32)
            between_res = tau[:, np.newaxis] * self.between_eps[idxs, m]
            # shape (N, 1) * E => (N, E)
            gmf = exp(mean[:, np.newaxis] + within_res + between_res,
                      im != 'MMI')
            self.sig[idxs, m] = tau.max()  # from shape (N, 1) => scalar
        return gmf  # shapes (N, E)


# this is not used in the engine; it is still useful for usage in IPython
# when demonstrating hazardlib capabilities
def ground_motion_fields(rupture, sites, imts, gsim, truncation_level,
                         realizations, correlation_model=None, seed=0):
    """
    Given an earthquake rupture, the ground motion field calculator computes
    ground shaking over a set of sites, by randomly sampling a ground shaking
    intensity model. A ground motion field represents a possible 'realization'
    of the ground shaking due to an earthquake rupture.

    .. note::

     This calculator is using random numbers. In order to reproduce the
     same results numpy random numbers generator needs to be seeded.

    :param openquake.hazardlib.source.rupture.Rupture rupture:
        Rupture to calculate ground motion fields radiated from.
    :param openquake.hazardlib.site.SiteCollection sites:
        Sites of interest to calculate GMFs.
    :param imts:
        List of intensity measure type objects (see
        :mod:`openquake.hazardlib.imt`).
    :param gsim:
        Ground-shaking intensity model, instance of subclass of either
        :class:`~openquake.hazardlib.gsim.base.GMPE` or
        :class:`~openquake.hazardlib.gsim.base.IPE`.
    :param truncation_level:
        Float, number of standard deviations for truncation of the intensity
        distribution
    :param realizations:
        Integer number of GMF simulations to compute.
    :param correlation_model:
        Instance of correlation model object. See
        :mod:`openquake.hazardlib.correlation`. Can be ``None``, in which case
        non-correlated ground motion fields are calculated. Correlation model
        is not used if ``truncation_level`` is zero.
    :param int seed:
        The seed used in the numpy random number generator
    :returns:
        Dictionary mapping intensity measure type objects (same
        as in parameter ``imts``) to 2d numpy arrays of floats,
        representing different simulations of ground shaking intensity
        for all sites in the collection. First dimension represents
        sites and second one is for simulations.
    """
    cmaker = ContextMaker(rupture.tectonic_region_type, {gsim: U32([0])},
                          dict(truncation_level=truncation_level,
                               imtls={str(imt): np.array([0.])
                                      for imt in imts}))
    cmaker.oq.calculation_mode = 'scenario'
    ebr = EBRupture(
        rupture, source_id=0, trt_smr=0, n_occ=realizations, id=0, e0=0)
    ebr.seed = seed
    N, E = len(sites), realizations
    gc = GmfComputer(ebr, sites, cmaker, correlation_model)
    df = gc.compute_all()
    res = {}
    for m, imt in enumerate(gc.imts):
        res[imt] = arr = np.zeros((N, E), F32)
        for sid, eid, gmv in zip(df.sid, df.eid, df[str(imt)]):
            arr[sid, eid] = gmv
    return res
