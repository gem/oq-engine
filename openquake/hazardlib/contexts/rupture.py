# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2018-2026 GEM Foundation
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
# along with OpenQuake.  If not, see <http://www.gnu.org/licenses/>.

"""Build context rows for individual ruptures and cache section distances."""

import numpy
import shapely

from openquake.baselib.general import RecordBuilder, getsizeof
from openquake.hazardlib.calc.filters import get_distances, get_dparam
from openquake.hazardlib.geo import multiline
from openquake.hazardlib.tom import NegativeBinomialTOM

# These coordinates were provided by M Gerstenberger (personal
# communication, 10 August 2018)
cshm_polygon = shapely.geometry.Polygon([(171.6, -43.3), (173.2, -43.3),
                                         (173.2, -43.9), (171.6, -43.9)])


def _get(surfaces, param, dparam, mask=slice(None)):
    arr = numpy.array([dparam[sec.idx, param][mask] for sec in surfaces])
    return arr  # shape (S, N, ...)


def _get_tu(rup, dparam, mask):
    tor = rup.surface.tor
    arr = _get(rup.surface.surfaces, 'tuw', dparam, mask)
    S, N = arr.shape[:2]
    # keep the flipped values and then reorder the surface indices
    # arr has shape (S, N, 2, 3) where 2 refer to the flipping
    tuw = numpy.zeros((S, N, 3), numpy.float32)
    for s in range(S):
        idx = tor.soidx[s]
        flip = int(tor.flipped[idx])
        tuw[s] = arr[idx, :, flip, :]  # shape (N, 3)
    return multiline.get_tu(tor.shift, tuw)


def set_distances(ctx, rup, r_sites, param, dparam, mask, tu):
    """
    Set the distance attributes on the context; also manages paired
    attributes like clon_lat and rx_ry0.
    """
    if not dparam:
        # no multifault
        if param == 'clon_clat':
            # Fetch the 3-col variant so cdep is populated; the public
            # 'clon_clat' stays (N, 2).
            dists = get_distances(rup, r_sites, 'clon_clat_cdep')
            ctx.clon = dists[:, 0]
            ctx.clat = dists[:, 1]
            ctx.cdep = dists[:, 2]
            return
        dists = get_distances(rup, r_sites, param)
        if param == 'rx_ry0':
            p0, p1 = param.split('_')  # paired attributes
            setattr(ctx, p0, dists[:, 0])
            setattr(ctx, p1, dists[:, 1])
        else:
            setattr(ctx, param, dists)
    else:
        # use the MultiLine object
        u_max = rup.surface.msparam['u_max']
        if param in ('rx', 'ry0'):
            tut, uut = tu
            '''
            # sanity check with the right parameters t, u
            t, u = rup.surface.tor.get_tu(r_sites)
            numpy.testing.assert_allclose(tut, t)
            numpy.testing.assert_allclose(uut, u)
            '''
            if param == 'rx':
                ctx.rx = tut
            elif param == 'ry0':
                neg = uut < 0
                ctx.ry0[neg] = numpy.abs(uut[neg])
                big = uut > u_max
                ctx.ry0[big] = uut[big] - u_max
        elif param == 'rjb':
            rjbs = _get(rup.surface.surfaces, 'rjb', dparam, mask)
            ctx['rjb'] = numpy.min(rjbs, axis=0)
            '''
            # sanity check with the right rjb
            rjb = rup.surface.get_joyner_boore_distance(r_sites)
            numpy.testing.assert_allclose(ctx.rjb, rjb)
            '''
        elif param == 'clon_clat':
            # Per-site closest section via argmin on cached rrups;
            # the cache stores the 3-col variant so cdep is available.
            coos = _get(rup.surface.surfaces, 'clon_clat_cdep', dparam, mask)
            rrups = _get(rup.surface.surfaces, 'rrup', dparam, mask)
            idx = numpy.argmin(rrups, axis=0)
            sites = numpy.arange(coos.shape[1])
            ctx['clon'] = coos[idx, sites, 0]
            ctx['clat'] = coos[idx, sites, 1]
            ctx['cdep'] = coos[idx, sites, 2]
        elif param in ('rtor', 'x_l'):
            # PFD metrics are not in msparam: use the surface methods, which
            # for a MultiSurface implement the 'segments' semantics
            setattr(ctx, param, get_distances(rup, r_sites, param))


class SectionCache(dict):
    """Distances keyed by section index and parameter for one site grid."""

    def __init__(self, src, sitecol, fewsites, needs_clon_clat=False):
        super().__init__()
        self.path = src.hdf5path
        self.fewsites = fewsites
        # needs_clon_clat from cmaker.REQUIRES_DISTANCES; cached
        # regardless of fewsites so GSIMs like Zhao2016 slab and
        # GridAdjustedGMPE closest-rupture work above the few-sites
        # threshold.
        self.needs_clon_clat = needs_clon_clat
        self.sids = sitecol.sids.copy()
        self.coords = (sitecol.lons.copy(), sitecol.lats.copy(),
                       sitecol.depths.copy())

    def matches(self, src, sitecol, fewsites, needs_clon_clat=False):
        # Site IDs can be reused for a different grid.
        return (self.path == src.hdf5path and self.fewsites == fewsites
                and self.needs_clon_clat == needs_clon_clat
                and numpy.array_equal(self.sids, sitecol.sids)
                and numpy.array_equal(self.coords[0], sitecol.lons)
                and numpy.array_equal(self.coords[1], sitecol.lats)
                and numpy.array_equal(self.coords[2], sitecol.depths))

    def build(self, src, sitecol):
        """Populate missing sections, publishing each complete set at once."""
        params = ('rrup', 'rjb', 'tuw')
        if self.fewsites or self.needs_clon_clat:
            # 3-col variant caches cdep alongside clon/clat.
            params += ('clon_clat_cdep',)
        for sec in src.get_sections(src.get_unique_idxs()):
            if (sec.idx, 'rrup') not in self:
                self.update({(sec.idx, par): get_dparam(sec, sitecol, par)
                             for par in params})

    @property
    def size_mb(self):
        return (getsizeof(self) + self.sids.nbytes +
                sum(coord.nbytes for coord in self.coords)) / 2**20

    def get_indices(self, sites):
        # The cache covers all sites, but _collapse_by_mag can use tiles.
        if len(sites) < len(self.sids):
            return numpy.searchsorted(self.sids, sites.sids)


def _get_zbot(rup, msparam):
    # Bottom-edge depth, needed for width estimation in CampbellBozorgnia2014.
    if msparam:
        return msparam['zbot']
    elif rup.surface and hasattr(rup, 'surfaces'):
        return rup.surface.zbot
    elif rup.surface:
        # An irregular kite surface is padded with NaNs.
        return numpy.nanmax(rup.surface.mesh.depths)
    else:
        return rup.hypocenter.depth


def _get_in_cshm(rup):
    # Used in the McVerry and Bradley GMPEs. This is really expensive.
    if not rup.surface:
        return False
    lons = rup.surface.mesh.lons.flatten()
    lats = rup.surface.mesh.lats.flatten()
    points_in_polygon = (
        shapely.geometry.Point(lon, lat).within(cshm_polygon)
        for lon, lat in zip(lons, lats))
    return any(points_in_polygon)


def _get_rup_param(rup, param, msparam, owner):
    # Use multi-fault section parameters where available.
    surface = rup.surface
    if param == 'mag':
        return numpy.round(rup.mag, 3)
    elif param == 'strike':
        return msparam['strike'] if msparam else surface.get_strike()
    elif param == 'dip':
        if msparam:
            return msparam['dip']
        dip = getattr(surface, 'original_dip', None)
        return dip if dip is not None else surface.get_dip()
    elif param == 'rake':
        return rup.rake
    elif param == 'ztor':
        return (msparam['ztor'] if msparam
                else surface.get_top_edge_depth())
    elif param == 'width':
        return msparam['width'] if msparam else surface.get_width()
    elif param == 'zbot':
        return _get_zbot(rup, msparam)
    elif param == 'length':
        # top rupture trace length (PFDHA); scalar per rupture
        return surface.get_tor_length() if surface else 0.0
    elif param == 'in_cshm':
        return _get_in_cshm(rup)
    elif param == 'hypo_lon':
        return rup.hypocenter.longitude
    elif param == 'hypo_lat':
        return rup.hypocenter.latitude
    elif param == 'hypo_depth':
        return rup.hypocenter.depth
    elif param == 'is_aftershock':
        # Set to True later in RmapMaker for ruptures with a non-zero
        # delta_rate. Without delta_rates it stays False
        return False
    elif param == 'crjb':
        # Centroid Joyner-Boore distance between an aftershock rup and
        # its main shock. Can be provided from the delta_rates CSV
        return numpy.nan
    else:
        raise ValueError('%s requires unknown rupture parameter %r' %
                         (owner, param))


def get_rparams(rup, required, msparam, owner):
    """
    :returns: a dictionary with the rupture parameters
    """
    dic = {param: _get_rup_param(rup, param, msparam, owner)
           for param in required}
    dic['occurrence_rate'] = getattr(rup, 'occurrence_rate', numpy.nan)
    if hasattr(rup, 'temporal_occurrence_model'):
        if isinstance(rup.temporal_occurrence_model,
                      NegativeBinomialTOM):
            dic['probs_occur'] = (
                rup.temporal_occurrence_model.get_pmf(
                    rup.occurrence_rate))
    elif hasattr(rup, 'probs_occur'):
        dic['probs_occur'] = rup.probs_occur

    return dic


def gen_rupture_context(cmaker, rup, sites, src_id, magdist, pos=None):
    """
    :param rup: a rupture
    :param sites: a (filtered) site collection
    :param src_id: source index
    :param magdist: the maximum integration distance
    :param pos: positions of the sites in the multifault cache or None
    :yields: a context array for the given rupture
    """
    dparam = cmaker.dparam
    if dparam:
        idx = slice(None) if pos is None else pos
        rrups = _get(rup.surface.surfaces, 'rrup', dparam, idx)
        rrup = numpy.min(rrups, axis=0)
    else:
        rrup = get_distances(rup, sites, 'rrup')
    mask = rrup <= magdist
    if not mask.any():
        return

    r_sites = sites.filter(mask)
    # to debug you can insert here
    # print(rup.surface.tor.get_tuw_df(r_sites))
    # import pdb; pdb.set_trace()

    ''' # sanity check
    true_rrup = rup.surface.get_min_distance(r_sites)
    numpy.testing.assert_allclose(true_rrup, rrup[mask])
    '''
    rparams = cmaker.get_rparams(rup)
    ctx = _make_ctx(cmaker.defaultdict, rparams, r_sites, rrup, mask)
    dmask = mask if pos is None else pos[mask]  # for the cache

    params = cmaker.REQUIRES_DISTANCES - {'rrup'}
    if (cmaker.fewsites or 'clon' in params or 'clat' in params
            or 'cdep' in params):
        params.add('clon_clat')

    # compute tu only once
    if dparam and ('rx' in params or 'ry0' in params):
        tu = _get_tu(rup, dparam, dmask)
    else:
        tu = None
    for param in params - {'clon', 'clat', 'cdep'}:
        set_distances(ctx, rup, r_sites, param, dparam, dmask, tu)

    # PFD multi-fault reference-line metrics: fill only the methods
    # the configured PFD models declare (cmaker.pfd_methods); single
    # surfaces fall back to the canonical trace-based metrics
    for method in getattr(cmaker, 'pfd_methods', ()):
        if method == 'segments':
            continue
        if rup.surface is not None and hasattr(
                rup.surface, 'get_ref_metrics'):
            r_km, x_l, l_km = rup.surface.get_ref_metrics(
                method, r_sites)
        else:
            r_km, x_l, l_km = ctx.rtor, ctx.x_l, ctx.length
        ctx['rtor_' + method] = r_km
        ctx['x_l_' + method] = x_l
        ctx['length_' + method] = l_km

    # Equivalent distances
    reqv_obj = (cmaker.reqv.get(cmaker.trt) if cmaker.reqv else None)
    if reqv_obj and not rup.surface:  # PointRuptures have no surface
        reqv = reqv_obj.get(ctx.repi, rup.mag)
        if 'rjb' in cmaker.REQUIRES_DISTANCES:
            ctx.rjb = reqv
        if 'rrup' in cmaker.REQUIRES_DISTANCES:
            ctx.rrup = numpy.sqrt(reqv**2 + rup.hypocenter.depth**2)

    for name in r_sites.array.dtype.names:
        setattr(ctx, name, r_sites[name])

    ctx.src_id = src_id
    if src_id >= 0:
        ctx.rup_id = rup.rup_id
    yield ctx


def _make_ctx(defaults, rparams, r_sites, rrup, mask):
    # Allocate one row per filtered site, with room for its occurrence PMF.
    dd = defaults.copy()
    try:
        po = rparams['probs_occur']
    except KeyError:
        dd['probs_occur'] = numpy.zeros(0)
    else:
        L = len(po) if len(po.shape) == 1 else po.shape[1]
        dd['probs_occur'] = numpy.zeros(L)
    ctx = RecordBuilder(**dd).zeros(len(r_sites))
    for par, val in rparams.items():
        ctx[par] = val

    ctx.rrup = rrup[mask]
    ctx.sids = r_sites.sids
    return ctx


# mock of a rupture used in the tests and in the SMT module of the OQ-MBTK
class RuptureContext:
    """
    Rupture calculation context for ground shaking intensity models.

    Instances of this class represent relevant features of a single rupture.
    Every GSIM class is required to declare what :attr:`rupture parameters
    <GroundShakingIntensityModel.REQUIRES_RUPTURE_PARAMETERS>` does it need.
    Only those required parameters are made available in a result context
    object.
    """
    src_id = 0
    rup_id = 0
    _slots_ = (
        'mag', 'strike', 'dip', 'rake', 'ztor', 'hypo_lon', 'hypo_lat',
        'hypo_depth', 'width', 'hypo_loc', 'length', 'src_id', 'rup_id')

    def __init__(self, param_pairs=()):
        for param, value in param_pairs:
            setattr(self, param, value)

    def size(self):
        """
        If the context is a multi rupture context, i.e. it contains an array
        of magnitudes and it refers to a single site, returns the size of
        the array, otherwise returns 1.
        """
        nsites = len(self.sids)
        if nsites == 1 and isinstance(self.mag, numpy.ndarray):
            return len(self.mag)
        return nsites

    # used in acme_2019
    def __len__(self):
        return len(self.sids)

    def __eq__(self, other):
        """
        Return True if ``other`` has same attributes with same values.
        """
        if isinstance(other, self.__class__):
            if self._slots_ == other._slots_:
                oks = []
                for s in self._slots_:
                    a, b = getattr(self, s, None), getattr(other, s, None)
                    if a is None and b is None:
                        ok = True
                    elif a is None and b is not None:
                        ok = False
                    elif a is not None and b is None:
                        ok = False
                    elif hasattr(a, 'shape') and hasattr(b, 'shape'):
                        if a.shape == b.shape:
                            ok = numpy.allclose(a, b)
                        else:
                            ok = False
                    else:
                        ok = a == b
                    oks.append(ok)
                return numpy.all(oks)
        return False
