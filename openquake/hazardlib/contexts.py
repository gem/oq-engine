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

import copy
import warnings
import operator
import numpy
from scipy.interpolate import interp1d

from openquake.baselib import config
from openquake.baselib.general import (
    DictArray, RecordBuilder, block_splitter,
    getsizeof)
from openquake.baselib.performance import Monitor, split_array
from openquake.hazardlib import valid, imt as imt_module
from openquake.hazardlib.const import IMC, StdDev, KNOWN_DISTANCES
from openquake.hazardlib import imc_conversion
from openquake.hazardlib.stats import ndtr
from openquake.hazardlib.site import SiteCollection, site_param_dt
from openquake.hazardlib.calc.filters import (
    SourceFilter, IntegrationDistance, magdepdist,
    get_dparam as get_dparam, get_distances as get_distances,
    getdefault, MINMAG, MAXMAG)
from openquake.hazardlib.collapse import collapse_ctx as collapse_ctx
from openquake.hazardlib.source import rupture
from openquake.hazardlib import source_weight
from openquake.hazardlib.source_weight import EPS as EPS, PAIR_COST as PAIR_COST
from openquake.hazardlib.point_contexts import (
    CLOSEST_KEYS, estimate_nctxs as estimate_nctxs, genctxs_Pp as genctxs_Pp)
from openquake.hazardlib import gsim_computer, map_array, rupture_contexts
from openquake.hazardlib.rupture_contexts import (
    SectionCache as SectionCache, cshm_polygon as cshm_polygon,
    set_distances as set_distances)
from openquake.hazardlib.map_array import size as size
from openquake.hazardlib.gsim_computer import (
    num_eff_gsims as num_eff_gsims, set_poes as set_poes,
    zero_weight as zero_weight)

U8 = numpy.uint8
I32 = numpy.int32
U32 = numpy.uint32
F16 = numpy.float16
F32 = numpy.float32
F64 = numpy.float64
TWO20 = 2**20
TWO16 = 2**16
TWO24 = 2**24
TWO32 = 2**32
STD_TYPES = (StdDev.TOTAL, StdDev.INTER_EVENT, StdDev.INTRA_EVENT)
MEA = 0
STD = 1

# max number of (expected) contexts held in memory at the same time when
# collapsing, see _collapse_by_mag; 5 millions gave workers of over 11 GB
# in the CHN model
COLLAPSE_PAIRS = 2_000_000
bymag = operator.attrgetter('mag')

def concat(ctxs):
    """
    Concatenate context arrays
    """
    if not ctxs:
        return []
    ctx = ctxs[0]
    # if ctx has probs_occur, it is assumed to be non-poissonian
    if hasattr(ctx, 'probs_occur') and ctx.probs_occur.shape[1] >= 1:
        # case 27, 29, 62, 65, 75, 78, 80
        [shp] = list(set(ctx.probs_occur.shape[1] for ctx in ctxs))
        p_array = [p for p in ctxs if p.probs_occur.shape[1] == shp]
        out = numpy.concatenate(p_array).view(numpy.recarray)
    else:
        out = numpy.concatenate(ctxs).view(numpy.recarray)
    return out


def trivial(ctx, name):
    """
    :param ctx: a recarray
    :param name: name of a parameter
    :returns: True if the parameter is missing or single valued
    """
    if name not in ctx.dtype.names:
        return True
    return len(numpy.unique(numpy.float32(ctx[name]))) == 1


class Oq(object):
    """
    A mock for OqParam
    """
    af = None
    impact = False
    total_residual_correlation_model = None
    correlation_strategy = 'cholesky_decomposition'
    mea_tau_phi = False
    split_sources = True
    keep_rupdata = True
    use_rates = False
    with_betw_ratio = None
    infer_occur_rates = False
    minimum_intensity = {}
    sec_imts = []
    inputs = ()

    def __init__(self, **hparams):
        vars(self).update(hparams)

    @property
    def min_iml(self):
        try:
            imtls = self.imtls
        except AttributeError:
            imtls = self.hazard_imtls
        return numpy.array([1E-10 for imt in imtls])

    def get_max_iml(self):
        return numpy.full(len(self.imtls), numpy.nan)

    def get_reqv(self):
        if 'reqv' not in self.inputs:
            return
        return {key: valid.RjbEquivalent(value)
                for key, value in self.inputs['reqv'].items()}


class FarAwayRupture(Exception):
    """Raised if the rupture is outside the maximum distance for all sites"""


def get_num_distances(gsims):
    """
    :returns: the number of distances required for the given GSIMs
    """
    dists = set()
    for gsim in gsims:
        dists.update(gsim.REQUIRES_DISTANCES)
    return len(dists)


# NB: minimum_magnitude is ignored
def _interp(param, name, trt):
    try:
        mdd = param[name]
    except KeyError:
        return magdepdist([(MINMAG, 1000), (MAXMAG, 1000)])
    if isinstance(mdd, IntegrationDistance):
        return mdd(trt)
    elif isinstance(mdd, dict):
        if mdd:
            magdist = getdefault(mdd, trt)
        else:
            magdist = [(MINMAG, 1000), (MAXMAG, 1000)]
        return magdepdist(magdist)
    return mdd


def simple_cmaker(gsims, imts, **params):
    """
    :returns: a simplified ContextMaker for use in the tests
    """
    dic = dict(imtls={imt: [0] for imt in imts})
    dic.update(**params)
    return ContextMaker('*', gsims, dic)


def _fix(gsimdict, betw):
    if betw:
        out = {}
        for gsim, uints in gsimdict.items():
            if len(gsim.DEFINED_FOR_STANDARD_DEVIATION_TYPES) == 1:
                out[valid.modified_gsim(gsim, add_between_within_stds=betw)] \
                    = uints
            else:
                out[gsim] = uints
        return out
    return gsimdict


class ContextMaker(object):
    """
    A class to manage the creation of contexts and to compute mean/stddevs
    and possibly PoEs.

    :param trt: tectonic region type string
    :param gsims: list of GSIMs or a dictionary gsim -> rlz indices
    :param oq:
       dictionary of parameters like the maximum_distance, the IMTLs,
       the investigation time, etc, or an OqParam instance
    :param extraparams:
       additional site parameters to consider, used only in the tests

    NB: the trt can be different from the tectonic region type for which
    the underlying GSIMs are defined. This is intentional.
    """
    REQUIRES = ['DISTANCES', 'SITES_PARAMETERS', 'RUPTURE_PARAMETERS']
    deltagetter = None
    fewsites = False
    ilabel = None
    tom = None
    cluster = None  # set in RmapMaker
    dt = 0

    @property
    def cross_correl(self):
        """Compatibility alias for the total-residual correlation model."""
        return self.total_residual_correlation_model

    @cross_correl.setter
    def cross_correl(self, model):
        self.total_residual_correlation_model = model

    def __init__(self, trt, gsims, oq, monitor=Monitor(), extraparams=()):
        self.trt = trt
        if isinstance(oq, dict):
            # this happens when instantiating RuptureData in extract.py
            param = oq
            oq = Oq(**param)
            self.mags = param.get('mags', ())  # list of strings %.2f
            self.total_residual_correlation_model = param.get(
                'total_residual_correlation_model',
                param.get('cross_correl'))
        else:  # OqParam
            param = vars(oq)
            param['reqv'] = oq.get_reqv()
            param['af'] = getattr(oq, 'af', None)
            try:
                resolver = oq.get_total_residual_correlation_model
            except AttributeError:
                self.total_residual_correlation_model = getattr(
                    oq, 'total_residual_correlation_model', None)
                if self.total_residual_correlation_model is None:
                    self.total_residual_correlation_model = getattr(
                        oq, 'cross_correl', None)
            else:
                self.total_residual_correlation_model = resolver()
            self.imtls = oq.imtls
            try:
                self.mags = oq.mags_by_trt[trt]
            except AttributeError:
                self.mags = ()
            except KeyError:  # missing TRT but there is only one
                [(_, self.mags)] = oq.mags_by_trt.items()

        if oq.with_betw_ratio:
            betw_ratio = {'with_betw_ratio': oq.with_betw_ratio}
        elif oq.impact:
            betw_ratio = {'with_betw_ratio': 1.7}  # same as in GEESE
        else:
            betw_ratio = {}
        if isinstance(gsims, dict):
            self.gsims = _fix(gsims, betw_ratio)
        else:
            self.gsims = _fix({gsim: U32([i]) for i, gsim in enumerate(gsims)},
                              betw_ratio)
        # NB: gsim_idx is the index of each gsim in the list, i.e. the id
        # identifying a gsim of the group; it is used to label the GMFs
        # (see calc.gmf) and the contexts (see the gid column of the rup
        # dataframe)
        self.gsim_idx = numpy.arange(len(gsims), dtype=numpy.uint16)
        self._gid = None  # explicit output binding for postprocessors
        self.oq = oq
        self.monitor = monitor
        self._init1(param)
        self._init2(param, extraparams)
        self.set_imts_conv()
        self.init_monitoring(self.monitor)

    def _init1(self, param):
        self.dparam = None  # SectionCache for multifault sources
        self.source_mb = 0  # cumulative size of processed sources
        if 'poes' in param:
            self.poes = param['poes']
        if 'imtls' in param:
            for imt in param['imtls']:
                if not isinstance(imt, str):
                    raise TypeError('Expected string, got %s' % type(imt))
            self.imtls = param['imtls']
        elif 'hazard_imtls' in param:
            self.imtls = imt_module.dictarray(param['hazard_imtls'])
        elif not hasattr(self, 'imtls'):
            raise KeyError('Missing imtls in ContextMaker!')
        self.max_sites_disagg = param.get('max_sites_disagg', 10)
        self.disagg_by_src = param.get('disagg_by_src', False)
        self.horiz_comp_target = imc_conversion.target_from_name(
            param.get('horiz_comp_to', ''))
        self.maximum_distance = _interp(param, 'maximum_distance', self.trt)
        if 'pointsource_distance' not in param:
            self.pointsource_distance = float(
                config.performance.pointsource_distance)
        else:
            self.pointsource_distance = getdefault(
                param['pointsource_distance'], self.trt)
        self.minimum_distance = param.get('minimum_distance', 0)
        self.investigation_time = param.get('investigation_time')
        self.ses_seed = param.get('ses_seed', 42)
        self.ses_per_logic_tree_path = param.get('ses_per_logic_tree_path', 1)
        self.truncation_level = param.get('truncation_level', 99.)
        self.truncation_level_between = param.get('truncation_level_between')
        if self.truncation_level_between is None:
            self.truncation_level_between = self.truncation_level
        self.truncation_level_within = param.get('truncation_level_within')
        if self.truncation_level_within is None:
            self.truncation_level_within = self.truncation_level
        self.phi_b = ndtr(self.truncation_level)
        self.num_epsilon_bins = param.get('num_epsilon_bins', 1)
        self.disagg_bin_edges = param.get('disagg_bin_edges', {})
        self.ps_grid_spacing = param.get('ps_grid_spacing')
        self.collapse_precision = param.get('collapse_precision', 0)
        self.split_sources = self.oq.split_sources

    def _init2(self, param, extraparams):
        for req in self.REQUIRES:
            reqset = set()
            for gsim in self.gsims:
                reqset.update(getattr(gsim, 'REQUIRES_' + req))
                if getattr(self.oq, 'af', None) and req == 'SITES_PARAMETERS':
                    reqset.add('ampcode')
            setattr(self, 'REQUIRES_' + req, reqset)
        self.min_iml = self.oq.min_iml
        self.reqv = param.get('reqv')
        if self.reqv is not None:
            self.REQUIRES_DISTANCES.add('repi')
        # NB: REQUIRES_DISTANCES is empty when gsims = [FromFile]
        REQUIRES_DISTANCES = self.REQUIRES_DISTANCES | {'rrup'}
        reqs = (sorted(self.REQUIRES_RUPTURE_PARAMETERS) +
                sorted(self.REQUIRES_SITES_PARAMETERS | set(extraparams)) +
                sorted(REQUIRES_DISTANCES))
        dic = {}
        for req in reqs:
            if req in site_param_dt:
                dt = site_param_dt[req]
                if isinstance(dt, tuple):  # (string_, size)
                    dic[req] = b'X' * dt[1]
                else:
                    dic[req] = dt(0)
            else:
                dic[req] = 0.
        dic['src_id'] = I32(0)
        dic['rup_id'] = U32(0)
        dic['sids'] = U32(0)
        dic['rrup'] = F64(0)
        dic['occurrence_rate'] = F64(0)
        self.defaultdict = dic
        self.shift_hypo = param.get('shift_hypo')

    def init_monitoring(self, monitor):
        # instantiating child monitors, may be called in the workers
        self.gmf_mon = monitor('computing mean_std', measuremem=False)
        self.poe_mon = monitor('get_poes', measuremem=False)
        self.ir_mon = monitor('iter_ruptures', measuremem=False)
        self.sec_mon = monitor('building dparam', measuremem=False)
        self.delta_mon = monitor('getting delta_rates', measuremem=False)
        # NB: building the contexts (distances + rupture parameters +
        # recarray) is by far the most expensive operation of the classical
        # calculator, so it is monitored even if the monitor is entered
        # once per rupture; the counts tell how many ruptures were
        # considered (the ruptures beyond the integration time included)
        self.ctx_mon = monitor('building contexts', measuremem=False)
        # the updates of the probability maps of the variants, see
        # rmap_maker.update_variants
        self.upd_mon = monitor('updating pnes', measuremem=False)
        self.task_no = getattr(monitor, 'task_no', 0)
        self.out_no = getattr(monitor, 'out_no', self.task_no)
        # [0] contexts after collapsing, [1] removed by collapse_precision,
        # [2] contexts before collapse_precision for the gridding baseline,
        # [3] contexts saved by the variant sources optimization, i.e. the
        # extra contexts the variants would generate if computed separately
        # (see rmap_maker.update_variants), [4] estimated contexts of the
        # gridded point sources without gridding (see _count_nogrid)
        self.cfactor = numpy.zeros(5)

    def copy(self, **kw):
        """
        :returns: a copy of the ContextMaker with modified attributes
        """
        new = copy.copy(self)
        for k, v in kw.items():
            setattr(new, k, v)
        if 'imtls' in kw:
            new.set_imts_conv()
        return new

    def restrict(self, imts, step=1):
        """
        :param imts: a list of IMT strings subset of the full list
        :param step: keep one level every step (default all the levels)
        :returns: a new ContextMaker involving less IMTs (and levels)
        """
        new = copy.copy(self)
        new.imtls = DictArray({imt: self.imtls[imt][::step] for imt in imts})
        new.set_imts_conv()
        return new

    def set_imts_conv(self):
        """
        Set the .imts list and .conv dictionary for the horizontal component
        conversion (if any). Also set the .loglevels.
        """
        self.loglevels = DictArray(self.imtls) if self.imtls else {}
        with warnings.catch_warnings():
            # avoid RuntimeWarning: divide by zero encountered in log
            warnings.simplefilter("ignore")
            for imt in self.loglevels:
                imls = self.loglevels[imt]
                if (imls[1:] < imls[:-1]).any():
                    raise ValueError(f'The imls for {imt} are not sorted')
                if imt != 'MMI':
                    self.loglevels[imt] = numpy.log(imls)
        self.imts = tuple(imt_module.from_string(im) for im in self.imtls)
        # per-gsim, per-imt horizontal-component conversion steps; each
        # entry is a tuple of (kind, conv_median, conv_sigma, ratio_sigma)
        # steps produced by imc_conversion.apply_conversion, converting the
        # gsim's native component to self.horiz_comp_target
        self.conv = {}
        tgt = self.horiz_comp_target
        if tgt is None:
            return  # do not convert
        for gsim in self.gsims:
            self.conv[gsim] = {}
            src = gsim.DEFINED_FOR_INTENSITY_MEASURE_COMPONENT
            if not src:  # for GMPETables
                continue
            if not isinstance(src, IMC):
                raise ValueError(
                    f"{gsim.__class__.__name__}."
                    f"DEFINED_FOR_INTENSITY_MEASURE_COMPONENT "
                    f"is not an instance of const.IMC")
            if src is tgt:
                continue  # already in the target component
            if not imc_conversion.can_convert(src, tgt):
                imc_conversion.log_unsupported(
                    gsim.__class__.__name__, src, tgt)
                continue
            self.conv[gsim] = {
                imt: imc_conversion.apply_conversion(src, tgt, imt)
                for imt in self.imts}

    @property
    def gid(self):
        """
        :returns: the ids of the columns of the rates generated by this
            cmaker, i.e. the gids of an index of rate attribution if the
            cmaker has an explicit output binding, otherwise
            the gsim_idx, since for a whole group the ids of the rates
            and the indexes of the gsims coincide
        """
        return self.gsim_idx if self._gid is None else self._gid

    @gid.setter
    def gid(self, gids):
        self._gid = gids

    def split(self, blocksize):
        """
        Split the ContextMaker by blocks of GSIMs
        """
        for gsim_idx, wei, gsims in zip(block_splitter(self.gsim_idx,
                                                       blocksize),
                                         block_splitter(self.wei, blocksize),
                                         block_splitter(self.gsims,
                                                        blocksize)):
            new = copy.copy(self)
            new.gsims = gsims
            new.gsim_idx = gsim_idx
            new.wei = wei
            yield new

    @property
    def _gsim_computer(self):
        # Copies and restricted makers can have different IMTs and conversions.
        return gsim_computer.GsimComputer(
            self.imts, self.conv, self.truncation_level)

    def apply_horiz_comp_conv(self, mean_stds, gsim):
        """
        Convert ground-motion from the GSIM's native horizontal component
        to "horiz_comp_target".

        The ratio used for each component pair is (SA source listed;
        PGA/PGV come from BB06 Table 2 or the BK17 electronic
        supplement as applicable):

        - GMRotI50 <-> GEOM:      BB06 Table 3 (SA); BK17 e-supp (PGA/PGV)
        - RANDOM   <-> GEOM:      BB06 Tables 2, 3
        - RotD50   <-> GEOM:      BK17 Table 2 col 2 + e-supp
        - Larger   <-> GEOM:      BK17 Table 2 col 5 + e-supp
        - RotD50   <-> GMRotI50:  BK17 Table 2 col 1 + e-supp
        - Larger   <-> GMRotI50:  BK17 Table 2 col 4 + e-supp
        - Larger   <-> RotD50:    BK17 Table 2 col 6 + e-supp
        - RotD100  <-> RotD50:    BK17 Table 2 col 3 + e-supp

        GSIMs whose native component has no direct ratio to the target
        (e.g. RANDOM <-> RotD50, RotD100 <-> GEOM) are logged and left
        unconverted.
        """
        self._gsim_computer.apply_horiz_comp_conv(mean_stds, gsim)

    @property
    def scenario(self):
        """
        True if scenario
        """
        return 'scenario' in self.oq.calculation_mode

    @property
    def Z(self):
        """
        :returns: the number of realizations associated to self
        """
        return sum(len(rlzs) for rlzs in self.gsims.values())

    def new_ctx(self, size):
        """
        :returns: a recarray of the given size full of zeros
        """
        return RecordBuilder(**self.defaultdict).zeros(size)

    def recarray(self, ctxs):
        """
        :params ctxs: a non-empty list of homogeneous contexts
        :returns: a recarray, possibly collapsed
        """
        assert ctxs
        dd = self.defaultdict.copy()
        if not hasattr(ctxs[0], 'probs_occur'):
            for ctx in ctxs:
                ctx.probs_occur = numpy.zeros(0)
            np = 0
        else:
            shps = [ctx.probs_occur.shape for ctx in ctxs]
            np = max(i[1] if len(i) > 1 else i[0] for i in shps)
        dd['probs_occur'] = numpy.zeros(np)
        C = sum(len(ctx) for ctx in ctxs)
        ra = RecordBuilder(**dd).zeros(C)
        start = 0
        for ctx in ctxs:
            if self.minimum_distance:
                for name in self.REQUIRES_DISTANCES:
                    array = ctx[name]
                    small_distances = array < self.minimum_distance
                    if small_distances.any():
                        array = numpy.array(array)  # make a copy first
                        array[small_distances] = self.minimum_distance
                        ctx[name] = array
            slc = slice(start, start + len(ctx))
            for par in dd:
                if par == 'rup_id':
                    val = getattr(ctx, par)
                else:
                    val = getattr(ctx, par, numpy.nan)
                if par == 'clon_clat':
                    ra['clon'][slc] = ctx.clon
                    ra['clat'][slc] = ctx.clat
                else:
                    getattr(ra, par)[slc] = val
            ra.sids[slc] = ctx.sids
            start = slc.stop
        return ra

    def get_ctx_params(self):
        """
        :returns: the interesting attributes of the context
        """
        params = {'occurrence_rate', 'sids', 'src_id',
                  'probs_occur', 'clon', 'clat', 'rrup'}
        params.update(self.REQUIRES_RUPTURE_PARAMETERS)
        for dparam in self.REQUIRES_DISTANCES:
            params.add(dparam + '_')
        return params

    def from_planar(self, rup, hdist, step, point='TC', toward_azimuth=90.,
                    direction='positive'):
        """
        :param rup:
            a BaseRupture instance with a PlanarSurface and site parameters

        :returns: a context array for the sites around the rupture
        """
        sitecol = SiteCollection.from_planar(
            rup, point='TC', toward_azimuth=toward_azimuth,
            direction=direction, hdist=hdist, step=step,
            req_site_params=self.REQUIRES_SITES_PARAMETERS)
        ctxs = list(self.genctxs([rup], sitecol, src_id=0))
        return self.recarray(ctxs)

    def from_srcs(self, srcs, sitecol, psdists=()):
        # used in disagg.disaggregation and in the calibration of the
        # pointsource_distance (with psdists)
        """
        :param srcs: a list of Source objects with consistent TOM
        :param sitecol: a SiteCollection instance
        :param psdists: if given, a sorted list of pointsource distances
        :returns: a context array or, if psdists is given, a dictionary
                  pointsource distance -> context array

        NB: the number of close sites is stored in the .nsites attribute
        of each source
        """
        ctxs = []
        bypsd = [[] for _ in psdists]  # contexts for each distance
        srcfilter = SourceFilter(sitecol, self.maximum_distance)
        for i, src in enumerate(srcs):
            if src.id == -1:  # not set yet
                src.id = i
            sites = srcfilter.get_close_sites(src)
            src.nsites = 0 if sites is None else len(sites)
            if sites is None:
                continue
            elif not psdists:
                ctxs.extend(self.get_ctxs(src, sites))
            elif getattr(src, 'location', None):  # point source
                # the contexts are shared between the distances
                self._init_sites(sites)
                for ks, ctx in genctxs_Pp(src, sites, self,
                                          self.collapse_precision, psdists):
                    for k in ks:
                        bypsd[k].append(ctx)
            else:  # the pointsource distance is irrelevant
                for ctx in self.get_ctxs(src, sites):
                    for lst in bypsd:
                        lst.append(ctx)
        if psdists:
            return {psd: concat(lst) for psd, lst in zip(psdists, bypsd)}
        return concat(ctxs)

    def get_rparams(self, rup):
        """
        :returns: a dictionary with the rupture parameters
        """
        msparam = rup.surface.msparam if self.dparam else None
        return rupture_contexts.get_rparams(
            rup, self.REQUIRES_RUPTURE_PARAMETERS, msparam, type(self).__name__)

    def genctxs(self, same_mag_rups, sites, src_id):
        """
        :params same_mag_rups: a list of ruptures
        :param sites: a (filtered) site collection
        :param src_id: source index
        :yields: a context array for each rupture
        """
        magdist = self.maximum_distance(same_mag_rups[0].mag)
        pos = self.dparam.get_indices(sites) if self.dparam else None
        for rup in same_mag_rups:
            # NB: the monitor is entered once per rupture, since the
            # building of the contexts is the critical section; the
            # contexts are yielded outside the monitor, otherwise the time
            # spent by the caller (the PoE update) would be counted too.
            # Only the contexts of a single rupture are held in memory
            with self.ctx_mon:
                ctxs = list(rupture_contexts.gen_rupture_context(
                    self, rup, sites, src_id, magdist, pos))
            yield from ctxs

    # this is called for non-point sources (or point sources in preclassical)
    def gen_contexts(self, rups_sites, src_id):
        """
        :yields: the old-style RuptureContexts generated by the source
        """
        for rups, sites in rups_sites:  # ruptures with the same magnitude
            yield from self.genctxs(rups, sites, src_id)

    def _collapse_by_mag(self, src, rups_sites, src_id, prec):
        # fraction of the (rupture, site) pairs giving a context, estimated
        # in preclassical (see estimate_weight), otherwise 1
        frac = getattr(src, 'ctx_frac', 1.)
        for rups, sites in rups_sites:  # ruptures with the same magnitude
            # the sites are split in tiles to avoid running out of memory for
            # HimalayanTrust in CHN, which has over 50,000 ruptures per mag;
            # since the work per rupture is repeated for each tile, the tiles
            # are sized on the expected contexts, not on all the pairs
            nctxs = frac * len(rups) * len(sites)
            ntiles = int(numpy.ceil(nctxs / COLLAPSE_PAIRS))
            for tile in sites.split_in_tiles(ntiles):
                ctxs = list(self.genctxs(rups, tile, src_id))
                if ctxs:  # otherwise no rupture is close to the sites
                    ctx = self.recarray(ctxs)
                    out = collapse_ctx(
                        ctx, self.REQUIRES_RUPTURE_PARAMETERS,
                        self.REQUIRES_DISTANCES, prec)
                    self.cfactor[1] += len(ctx) - len(out)  # removed
                    yield out

    # called before building the contexts for the given sites
    def _init_sites(self, sitecol):
        self.fewsites = len(sitecol.complete) <= self.max_sites_disagg
        if self.fewsites or self.REQUIRES_DISTANCES & CLOSEST_KEYS:
            self.defaultdict['clon'] = F64(0.)
            self.defaultdict['clat'] = F64(0.)

    def get_ctxs(self, src, sitecol, src_id=0, step=1):
        """
        :param src:
            a source object (already split) or a list of ruptures
        :param sitecol:
            a (filtered) SiteCollection
        :param src_id:
            integer source ID used where src is actually a list
        :param step:
            > 1 only in preclassical
        :returns:
            list of recarrays
        """
        self._init_sites(sitecol)
        if step == 1 and getattr(src, 'code', None) == b'F':
            with self.sec_mon:
                cache = self.dparam
                if cache is None or not cache.matches(
                        src, sitecol, self.fewsites):
                    # A shallow copy may still use the previous grid.
                    cache = SectionCache(src, sitecol, self.fewsites)
                cache.build(src, sitecol)
                self.dparam = cache
                self.source_mb += getsizeof(src) / TWO20
        else:
            self.dparam = None
        if getattr(src, 'location', None):
            # collapse only in classical, as for the other sources
            prec = 0
            if step == 1 and src_id != -1:
                prec = self.collapse_precision
            return (ctx for _ks, ctx in genctxs_Pp(src, sitecol, self, prec))
        elif hasattr(src, 'source_id'):  # other source
            minmag = self.maximum_distance.x[0]
            maxmag = self.maximum_distance.x[-1]
            with self.ir_mon:
                allrups = list(src.iter_ruptures(
                    shift_hypo=self.shift_hypo, step=step))
                # used in estimate_weight to correct for the subsampling
                src.num_sampled = len(allrups)
                for i, rup in enumerate(allrups):
                    rup.rup_id = src.offset + i
                allrups = sorted([rup for rup in allrups
                                  if minmag <= rup.mag <= maxmag],
                                 key=bymag)
                if not allrups:
                    return iter([])
                # sorted by mag by construction
                u32mags = U32([rup.mag * 100 for rup in allrups])
                rups_sites = [(rups, sitecol) for rups in split_array(
                    numpy.array(allrups), u32mags)]
            src_id = src.id
        else:  # in event based we get a list with a single rupture
            rups_sites = [(src, sitecol)]
            src_id = -1
        prec = self.collapse_precision
        # the non-parametric sources (code N) have no occurrence rates
        if (prec and step == 1 and src_id != -1 and src.code != b'N'):
            return self._collapse_by_mag(src, rups_sites, src_id, prec)
        ctxs = self.gen_contexts(rups_sites, src_id)
        if len(rups_sites) == 1 and not self.minimum_distance:
            # fast lane for event based with no minimum_distance
            return ctxs
        return (self.recarray([c]) for c in ctxs)

    def get_occ_rates(self, ctxt):
        """
        :param ctxt: context array generated by this ContextMaker
        :returns: occurrence rates, possibly from probs_occur[0]
        """
        # thanks to split_by_tom we can assume ctx to be homogeneous
        if numpy.isfinite(ctxt[0].occurrence_rate):
            return ctxt.occurrence_rate
        else:
            probs = [rec.probs_occur[0] for rec in ctxt]
            return -numpy.log(probs) / self.investigation_time

    # not used by the engine, it is meant for notebooks
    def get_poes(self, srcs, sitecol, tom=None, rup_mutex={}):
        """
        :param srcs: a list of sources with the same TRT
        :param sitecol: a SiteCollection instance with N sites
        :returns: an array of PoEs of shape (N, L, G)
        """
        ctx = self.from_srcs(srcs, sitecol)
        return self.get_pmap(ctx, tom, rup_mutex).array

    def _gen_poes(self, ctx):
        return gsim_computer.gen_poes_by_mag(self, ctx)

    def _gen_chunk_poes(self, ctx):
        return gsim_computer.gen_chunk_poes(self, ctx)

    def gen_poes(self, ctx, dtype=F64):
        """
        :param ctx: a vectorized context (recarray) of size N
        :param dtype: the dtype of the yielded poes, F64 (default) or F32
        :yields: poes, mean, sigma, tau, ctxt with poes of shape (N, L, G)
        """
        yield from gsim_computer.gen_poes(self, ctx, dtype)

    def get_pmap(self, ctx, tom=None, rup_mutex={}):
        """
        :param ctx: a context array
        :param tom: temporal occurrence model (default PoissonTom)
        :param rup_mutex: dictionary of weights (default empty)
        :returns: a MapArray
        """
        return map_array.get_pmap(self, ctx, tom, rup_mutex)

    def get_rmap(self, ctx, tom=None):
        """
        :param ctx: a context array
        :param tom: temporal occurrence model (default PoissonTom)
        :returns: a MapArray of rates of shape (N, L, G)

        NB: the rates are accumulated directly, without converting
        probabilities into rates
        """
        return map_array.get_rmap(self, ctx, tom)

    def update(self, pmap, ctx, rup_mutex=None):
        """
        :param pmap: probability map to update
        :param ctx: a context array
        :param rup_mutex: dictionary (src_id, rup_id) -> weight
        """
        return pmap.update(self, ctx, rup_mutex)

    # Also used by the GmfComputer
    def get_mean_stds(self, ctxs, split_by_mag=True):
        """
        :param ctxs: a list of contexts with N=sum(len(ctx) for ctx in ctxs)
        :param split_by_mag: where to split by magnitude
        :returns: an array of shape (4, G, M, N) with mean and stddevs
        """
        if all(isinstance(ctx, numpy.recarray) for ctx in ctxs):
            # contexts already vectorized
            recarrays = ctxs
        elif all(isinstance(ctx, numpy.ndarray) for ctx in ctxs):
            recarrays = [concat(ctxs)]
        else:  # vectorize the contexts
            recarrays = [self.recarray(ctxs)]
        if split_by_mag:
            recarr = numpy.concatenate(
                recarrays, dtype=recarrays[0].dtype).view(numpy.recarray)
            recarrays = split_array(recarr, U32(numpy.round(recarr.mag*100)))
        return self._gsim_computer.get_mean_stds(recarrays, self.gsims)

    def get_4MN(self, ctxs, gsim):
        """Called by the GmfComputer."""
        return self._gsim_computer.get_4MN(ctxs, gsim)

    # not used right now
    def get_att_curves(self, site, msr, mag, aratio=1., strike=0.,
                       dip=45., rake=-90):
        """
        :returns:
            4 attenuation curves mea, sig, tau, phi
            (up to 500 km from the site at steps of 5 km)
        """
        rup = rupture.get_planar(
            site, msr, mag, aratio, strike, dip, rake, self.trt)
        ctx = self.from_planar(rup, hdist=500, step=5)
        mea, sig, tau, phi = self.get_mean_stds([ctx])
        return (interp1d(ctx.rrup, mea),
                interp1d(ctx.rrup, sig),
                interp1d(ctx.rrup, tau),
                interp1d(ctx.rrup, phi))

    def estimate_weight(self, src, srcfilter):
        """Estimate the CPU cost of processing a source."""
        return source_weight.estimate_weight(self, src, srcfilter)

    def set_weight(self, sources, srcfilter):
        """Set the weight attribute on each prefiltered source."""
        source_weight.set_weight(self, sources, srcfilter)

    def __repr__(self):
        rlzs = sum(len(rlzs) for rlzs in self.gsims.values())
        return f'<{self.__class__.__name__} {self.trt} {rlzs=}>'


# see contexts_tests.py for examples of collapse
# probs_occur = functools.reduce(combine_pmf, (r.probs_occur for r in rups))
def combine_pmf(o1, o2):
    """
    Combine probabilities of occurrence; used to collapse nonparametric
    ruptures.

    :param o1: probability distribution of length n1
    :param o2: probability distribution of length n2
    :returns: probability distribution of length n1 + n2 - 1

    >>> combine_pmf([.99, .01], [.98, .02])
    array([9.702e-01, 2.960e-02, 2.000e-04])
    """
    n1 = len(o1)
    n2 = len(o2)
    o = numpy.zeros(n1 + n2 - 1)
    for i in range(n1):
        for j in range(n2):
            o[i + j] += o1[i] * o2[j]
    return o


# used in boore_atkinson_2008
def get_dists(ctx):
    """
    Extract the distance parameters from a context.

    :returns: a dictionary dist_name -> distances
    """
    return {par: dist for par, dist in vars(ctx).items()
            if par in KNOWN_DISTANCES}


# used in a few hazardlib tests, more or less replaces
# gsim.get_mean_and_stddevs(rctx, rctx, rctx, imt, stddev_types)
def mean_stds(rctx, gsim, imt, idx=[0, 1, 2, 3]):
    """
    :param rctx: a RuptureContext with site and distance information
    :param gsim: a GSIM instance
    :param imt: an IMT string
    :param idx: index (or list of indices) in the range 0..3 (default [0,1,2,3])
    :returns: array of shape N or (len(idx), N)
    """
    cmaker = simple_cmaker([gsim], [imt])
    ctx = cmaker.recarray([rctx])
    out = cmaker.get_mean_stds([ctx])
    return out[idx, 0, 0]


def get_mean_stds(gsim, ctx, imts, return_dicts=False, **kw):
    """
    :param gsim: a single GSIM or a a list of GSIMs
    :param ctx: a RuptureContext or a recarray of size N with same magnitude
    :param imts: a list of M IMT objects
    :param return_dicts: if True, returns 4 dictionaries keyed by IMT strings
    :param kw: additional keyword arguments
    :returns:
        an array of shape (4, M, N) obtained by applying the
        given GSIM, ctx amd imts, or an array of shape (G, 4, M, N)
    """
    single = hasattr(gsim, 'compute')
    kw['imtls'] = {imt.string: [0] for imt in imts}
    cmaker = ContextMaker('*', [gsim] if single else gsim, kw)
    out = cmaker.get_mean_stds([ctx], split_by_mag=False)  # (4, G, M, N)
    out = out[:, 0] if single else out
    if return_dicts:
        assert single
        return [{imt.string: out[o, m] for m, imt in enumerate(imts)}
                for o in range(4)]
    return out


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
