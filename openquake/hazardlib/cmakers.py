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

"""Build, group and reload context makers for source groups."""

import copy
from collections.abc import Sequence

import numpy

from openquake.baselib.general import decode
from openquake.hazardlib import InvalidFile
from openquake.hazardlib.contexts import ContextMaker
from openquake.hazardlib.contexts.maker import TWO24
from openquake.hazardlib.map_array import MapArray
from openquake.hazardlib.rmap_maker import RmapMaker
from openquake.hazardlib.site_amplification import AmplificationFunction
from openquake.hazardlib.tom import PoissonTOM


class ContextMakerSequence(Sequence):
    """
    Wrapper over a sequence of ContextMakers
    """
    def __init__(self, cmakers, inverse, trt_smrs):
        self.cmakers = cmakers
        self.inverse = inverse
        self.trt_smrs = trt_smrs

    @property
    def Gt(self):
        """
        The total number of gsims in the underlying context makers
        """
        return sum(len(cm.gsims) for cm in self.cmakers)

    def __getitem__(self, idx):
        return self.cmakers[idx]

    def __len__(self):
        return len(self.cmakers)

    def enumerate(self):
        for grp_id, inv in enumerate(self.inverse):
            yield grp_id, self[inv]

    def to_array(self, grp_ids=slice(None)):
        return numpy.array([self[inv] for inv in self.inverse[grp_ids]])

    def get_rmap(self, src_groups, sitecol):
        """
        :returns: a RateMap of shape (N, L, Gt)
        """
        cmakers = self.to_array()
        assert cmakers[0].oq.use_rates
        assert len(src_groups) == len(cmakers)
        L = cmakers[0].imtls.size
        rmap = MapArray(sitecol.sids, L, self.Gt).fill(0)
        for group, cmaker in zip(src_groups, cmakers):
            local = RmapMaker(cmaker, sitecol, group).make()['rmap']
            local.gid = cmaker.gsim_idx
            rmap += local
        return rmap

    def get_rmaps(self, sources, sitecol):
        """
        :param sources: a list of R variations of the same source
        :param sitecol: a SiteCollection instance
        :returns: a list of RateMaps of shape (N, L, G), one per smr
        """
        # FIXME: works only for logic trees not changing the geometries
        # and only for pointlike sources
        R = len(sources)
        cmaker = self.cmakers[0]
        assert cmaker.oq.use_rates
        assert len(self) == R, (len(self), R)
        L = cmaker.imtls.size
        G = len(cmaker.gsims)
        tom = PoissonTOM(cmaker.oq.investigation_time)
        pmaps = [MapArray(sitecol.sids, L, G, True).fill(0)
                 for rlz in range(R)]
        ctx = cmaker.from_srcs([sources[0]], sitecol)
        magrates = [{numpy.round(mag, 3): rate
                     for mag, rate in src.get_annual_occurrence_rates()}
                     for src in sources]
        for poes, mea, sig, tau, ctxt in cmaker.gen_poes(ctx):
            mag = ctxt.mag[0]  # ctxt contains a single magnitude
            for smr, magrate in enumerate(magrates):
                orate = ctxt.occurrence_rate / magrates[0][mag] * magrate[mag]
                with cmaker.upd_mon:
                    pmaps[smr].update_indep(poes, ctxt, tom.time_span, orate)
        return [pmap.to_rates() for pmap in pmaps]

    def combine_rates(self, rmap):
        """
        :returns: an array of shape (N, L, R) for the given site ID
        """
        N, L, G = rmap.array.shape
        assert self.Gt == G, (self.Gt, G)
        maxr = 0
        for cm in self.cmakers:
            for rlzs in cm.gsims.values():
                maxr = max(maxr, rlzs[-1])
        r0 = numpy.zeros((N, L, maxr + 1))
        g = 0
        for cm in self.cmakers:
            for i, rlzs in enumerate(cm.gsims.values()):
                rates = rmap.array[:, :, g]
                for rlz in rlzs:
                    r0[:, :, rlz] += rates
                g += 1
        return r0

    def __repr__(self):
        name = self.__class__.__name__
        return f'<{name} Gt={self.Gt}, groups={len(self.inverse)}>'


def get_unique_inverse(all_trt_smrs):
    """
    :returns: unique tuples trt_smrs and an array of indices
    """
    strings = [','.join(map(str, ts)) for ts in all_trt_smrs]
    unique, inverse = numpy.unique(strings, return_inverse=True)
    return [tuple(map(int, u.split(','))) for u in unique], inverse


def build_cmakers(all_trt_smrs, full_lt, oq):
    """
    :params all_trt_smrs: a list of arrays, one per source group
    :param full_lt: a FullLogicTree instance
    :param oq: object containing the calculation parameters
    :returns: computation-only ContextMakers with local GSIM columns
    """
    if not hasattr(full_lt, 'weights'):
        full_lt.init()
    unique_trt_smrs, inverse = get_unique_inverse(all_trt_smrs)
    if 'amplification' in oq.inputs and oq.amplification_method == 'kernel':
        df = AmplificationFunction.read_df(oq.inputs['amplification'])
        oq.af = AmplificationFunction.from_dframe(df)
    else:
        oq.af = None
    trts = list(full_lt.gsim_lt.values)
    cmakers, memberships = [], []
    for trt_smrs in unique_trt_smrs:
        rlzs_by_gsim = full_lt.get_rlzs_by_gsim(trt_smrs)
        if not rlzs_by_gsim:  # happens for gsim_lt.reduce() on empty TRTs
            continue
        trti = trt_smrs[0] // TWO24
        cm = ContextMaker(trts[trti], list(rlzs_by_gsim), oq)
        cm.trti = trti
        cmakers.append(cm)
        memberships.append(trt_smrs)
    return ContextMakerSequence(cmakers, inverse, memberships)


def get_cmakers(all_trt_smrs, full_lt, oq):
    """Bind group realizations and weights for GMFs and postprocessors."""
    cmakers = build_cmakers(all_trt_smrs, full_lt, oq)
    numbering = cmakers.trt_smrs
    gweights = full_lt.g_weights(numbering)[:, -1]
    for cm, ts, gids in zip(cmakers, numbering, full_lt.get_gids(numbering)):
        # Computation uses local GSIM columns. These consumers also need
        # the realization membership and weights of the complete group.
        rlzs = full_lt.get_rlzs_by_gsim(ts).values()
        cm.gsims = dict(zip(cm.gsims, rlzs))
        cm.gsim_idx = gids
        cm.wei = gweights[gids]
    return cmakers


def read_unc_ts_sets(dstore):
    """
    :param dstore: an open DataStore-like object
    :returns: the ordered list of unique trt_smrs tuples, one per
        realization set, or None if unc_ts_sets is not stored

    The stored row order determines the gid numbering.
    """
    # Preserve the stored order, which determines gid numbering.
    if 'unc_ts_sets' in dstore:
        return [tuple(t) for t in dstore['unc_ts_sets'][:]]


def read_cmakers(dstore, full_lt=None):
    """
    :param dstore: a DataStore-like object
    :param all_trt_smrs: a list of arrays
    :returns: an array of ContextMaker instances, one per source group
    """
    oq = dstore['oqparam']
    oq.mags_by_trt = {
        k: decode(v[:]) for k, v in dstore['source_mags'].items()}
    all_trt_smrs = dstore['trt_smrs'][:]
    if not full_lt:
        full_lt = dstore['full_lt'].init()
    cmakers = get_cmakers(all_trt_smrs, full_lt, oq)
    return cmakers


def read_full_lt_by_label(dstore, full_lt=None):
    """
    :param dstore: a DataStore-like object
    :param full_lt: FullLogicTree instance; if None, it is read from the dstore
    :returns: a dictionary label -> full_lt
    """
    oq = dstore['oqparam']
    full_lt = full_lt or dstore['full_lt'].init()
    glt = full_lt.gsim_lt
    attrs = vars(full_lt)
    dic = {'Default': full_lt}
    for label in oq.site_labels:
        dic[label] = flt = copy.copy(full_lt)
        dic[label].__dict__.update(attrs)
        dic[label]._rlzs_by = {}  # reset cache, tested in logictree/case_06
        flt.label = label
        dic[label].gsim_lt = dstore['gsim_lt' + label]
        flt.weights = numpy.array(
            [rlz.weight for rlz in flt.get_realizations()])

        # all gsim logic trees in the dictionary must have the same
        # trts and the same number of gsims per trt
        exp = list(glt.values)
        got = list(flt.gsim_lt.values)
        if exp != got:
            raise InvalidFile(
                f'{oq.inputs["gsim_logic_tree"]}: expected {exp} got {got}')
        for trt, gsims in full_lt.gsim_lt.values.items():
            got = len(gsims)
            exp = len(glt.values[trt])
            if exp != got:
                raise InvalidFile(
                    f'{oq.inputs["gsim_logic_tree"]}: expected {exp} gsims '
                    f'got {got} for {trt=}')

    # sanity check: the gids must be consistent
    unique_trt_smrs, _ = get_unique_inverse(dstore['trt_smrs'][:])
    default_gids = dic['Default'].get_gids(unique_trt_smrs)
    for label in list(dic)[1:]:
        gids = dic[label].get_gids(unique_trt_smrs)
        numpy.testing.assert_equal(gids, default_gids)
    return dic


# used in event_based
def read_cmaker(dstore, trt_smr):
    """
    :param dstore: a DataStore-like object
    :returns: a ContextMaker instance
    """
    oq = dstore['oqparam']
    full_lt = dstore['full_lt']
    trts = list(full_lt.gsim_lt.values)
    trt = trts[trt_smr // len(full_lt.sm_rlzs)]
    rlzs_by_gsim = full_lt._rlzs_by_gsim(trt_smr)
    return ContextMaker(trt, rlzs_by_gsim, oq)
