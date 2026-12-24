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

"""Evaluate GSIMs and exceedance probabilities for prepared contexts."""

import copy

import numpy

from openquake.baselib.general import gen_slices
from openquake.baselib.performance import Monitor
from openquake.hazardlib import imc_conversion, truncnorm
from openquake.hazardlib.gsim.nshmp_2014 import nga_west2_epistemic_adjustment
from openquake.hazardlib.gsim.backbone import (
    adjustment_options, group_gsims, run_adjustment)
from openquake.hazardlib.site_amplification import get_poes_site

F32 = numpy.float32
F64 = numpy.float64
TWO20 = 2 ** 20

MAX_CTX = 10_000  # max number of rows passed to the GMPEs, see gen_poes
# max bytes of the mean_stds of a chunk of contexts (32 bytes per row, GSIM
# and IMT), which bounds the memory with large logic trees
MAX_MS_BYTES = 64 * TWO20
# rows per slice in gen_chunk_poes: the PoEs of a slice stay in the CPU
# cache, while the overhead per slice is small (128 or 256 are optimal)
SLICE_ROWS = 128


def _is_regular(gsim):
    # True for the gsims computed by truncnorm.compute_poes in
    # gen_chunk_poes, False for the ones requiring the special cases
    # in set_poes
    return not (hasattr(gsim, 'weights_signs') or
                hasattr(gsim, 'mixture_model') or hasattr(gsim, 'weights'))


def zero_weight(gsim, imts, L1, out):
    # set to zero the PoEs of the IMTs with weight 0, set by the engine
    # when parsing the gsim logictree, see _build_branches; out has
    # shape (N, L)
    imtweight = getattr(gsim, 'weight', None)  # ImtWeight or None
    if imtweight:
        for m, imt in enumerate(imts):
            if imtweight.dic.get(imt) == 0:
                out[:, m * L1:(m + 1) * L1] = 0


class ColumnarContext(numpy.recarray):
    """
    A context array giving contiguous copies of its fields, which are built
    the first time a field is read. The fields of a structured array are
    interleaved, so reading them is slow: on the NGAWest2 GMPEs, which read
    many fields several times, this gives a 1.8x speedup.

    The GMPEs must not modify the fields in place, but they can replace them.
    The arrays derived from the context (slices, copies, etc) do not have
    the contiguous copies, i.e. they behave as regular record arrays.

    >>> dt = [('mag', F64), ('rrup', F64)]
    >>> ctx = numpy.array([(6., 10.), (7., 20.)], dt)
    >>> cctx = ColumnarContext.new(ctx)
    >>> cctx.rrup is cctx['rrup'], cctx.rrup.strides
    (True, (8,))
    >>> cctx[cctx.mag > 6.].rrup
    array([20.])
    """
    @classmethod
    def new(cls, ctx):
        """
        :param ctx: a structured array
        :returns: a view of it as a ColumnarContext, or the context itself
            if it is already a ColumnarContext or if it has additional
            attributes (see can15.utils.add_distances_east)
        """
        if getattr(ctx, '__dict__', None):
            return ctx
        self = ctx.view(cls)
        # NB: the derived arrays have an empty __dict__, i.e. no _columns
        self.__dict__['_columns'] = {}
        return self

    def _get(self, name):
        dic = object.__getattribute__(self, '__dict__')
        if '_columns' not in dic or name not in self.dtype.names:
            return
        column = dic['_columns'].get(name)
        if column is None:
            column = numpy.ndarray.__getitem__(self, name)
            column = numpy.array(column.view(numpy.ndarray), order='C')
            dic['_columns'][name] = column
        return column

    def __getattribute__(self, name):
        if name[0] != '_' and name != 'dtype':
            dic = object.__getattribute__(self, '__dict__')
            column = dic.get('_columns', dic).get(name)  # fast lane
            if column is None:
                column = self._get(name)
            if column is not None:
                return column
        return super().__getattribute__(name)

    def __getitem__(self, idx):
        if isinstance(idx, str):
            column = self._get(idx)
            if column is not None:
                return column
        return super().__getitem__(idx)

    def __setattr__(self, name, value):
        self.__dict__.get('_columns', {}).pop(name, None)
        super().__setattr__(name, value)

    def __setitem__(self, idx, value):
        columns = self.__dict__.get('_columns', {})
        if isinstance(idx, str):
            columns.pop(idx, None)
        else:
            columns.clear()
        super().__setitem__(idx, value)


class GsimComputer:
    """Evaluate prepared context arrays for a given set of IMTs."""

    def __init__(self, imts, conv, truncation_level):
        self.imts = imts
        self.conv = conv
        self.truncation_level = truncation_level

    def get_mean_stds(self, recarrays, gsims):
        """Return mean, sigma, tau and phi in GSIM, IMT and row order."""
        recarrays = [ColumnarContext.new(ctx) for ctx in recarrays]
        N = sum(len(ctx) for ctx in recarrays)
        M = len(self.imts)
        G = len(gsims)
        out = numpy.empty((4, G, M, N))
        for gsim in gsims:
            if gsim.conditional and not gsim.from_mgmpe:
                url = ('https://docs.openquake.org/oq-engine/master/manual/'
                       'contributing/implementing-new-gsim.html')
                raise NotImplementedError(
                    f'{gsim} was not instantiated with a '
                    f'ModifiableGMPE, please read {url}')
        # the GSIMs sharing a central computation are computed together
        # (see _compute_group), the other GSIMs one at the time
        singles, groups = group_gsims(gsims)
        for g, gsim in singles:
            out[:, g] = self.get_4MN(recarrays, gsim)
        for (compute_adj, apply_adj, _), pairs in groups.items():
            self._compute_group(recarrays, pairs, out, compute_adj,
                                apply_adj)
        return out

    # Share the backbone and spatial lookups for one context slice at a time.
    def _compute_group(self, ctxs, g_gsim_pairs, out, compute_adj,
                       apply_adj):
        # Every branch has the same central_key, so use the first GSIM
        # to compute the shared result.
        first, backbone = g_gsim_pairs[0]
        names = adjustment_options(apply_adj)
        start = 0
        for ctx in ctxs:
            slc = slice(start, start + len(ctx))
            out_central = out[:, first, :, slc]
            out_central.fill(0)
            adj = compute_adj(backbone, ctx, self.imts, out_central)
            # Shift the first branch last since its slot holds the backbone.
            for g, gsim in reversed(g_gsim_pairs):
                branch = out[:, g, :, slc]
                if g != first:
                    branch[:] = out_central
                run_adjustment(gsim, ctx, self.imts, branch, adj,
                               apply_adj, names)
            start = slc.stop
        for g, gsim in g_gsim_pairs:
            self._check_conv(out[:, g], gsim)

    def get_4MN(self, ctxs, gsim):
        """
        Called by the GmfComputer
        """
        N = sum(len(ctx) for ctx in ctxs)
        M = len(self.imts)
        out = numpy.zeros((4, M, N))
        compute = gsim.__class__.compute
        start = 0
        for ctx in ctxs:
            slc = slice(start, start + len(ctx))
            compute(gsim, ctx, self.imts, *out[:, :, slc])
            start = slc.stop
        self._check_conv(out, gsim)
        return out

    # Check the stddevs and apply the horizontal component conversion.
    def _check_conv(self, out, gsim):
        if (self.truncation_level not in (0, 1E-9, 99.) and
                (out[1] == 0.).any()):
            raise ValueError('Total StdDev is zero for %s' % gsim)
        if self.conv:
            self.apply_horiz_comp_conv(out, gsim)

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
        conv = self.conv.get(gsim)
        if not conv:
            return
        for m, imt in enumerate(self.imts):
            me, si, _ta, _ph = mean_stds[:, m]
            imc_conversion.apply_in_place((me, si), conv[imt])


def gen_poes_by_mag(cmaker, ctx):
    # NB: by construction ctx.mag contains a single magnitude;
    # the GMPEs are up to 2x slower per row on very large arrays (they
    # become memory bound), so the contexts are processed in chunks,
    # as it is important for big CollapsedPointSources
    step = min(MAX_CTX,
               MAX_MS_BYTES // (32 * len(cmaker.gsims) * len(cmaker.imtls)))
    for start in range(0, len(ctx), step):
        stop = min(start + step, len(ctx))
        for poes, mea, sig, tau, slc in gen_chunk_poes(
                cmaker, ctx[start:stop]):
            yield (poes, mea, sig, tau,
                   slice(slc.start + start, slc.stop + start))


def gen_chunk_poes(cmaker, ctx):
    (M, L1), G = cmaker.loglevels.array.shape, len(cmaker.gsims)

    # split large context arrays to avoid filling the CPU cache
    with cmaker.gmf_mon:
        computer = GsimComputer(cmaker.imts, cmaker.conv,
                                cmaker.truncation_level)
        mean_stdt = computer.get_mean_stds([ctx], cmaker.gsims)
    ll = cmaker.loglevels.array
    n = len(ctx)
    # the regular gsims are computed with a single call to
    # truncnorm.compute_poes per slice, the others with set_poes or
    # get_poes_site
    regular = numpy.array([not cmaker.oq.af and _is_regular(gsim)
                           for gsim in cmaker.gsims])
    with cmaker.poe_mon:
        # the tables of the PoE curves are built once per chunk
        tabs = truncnorm.build_tabs(mean_stdt, ll, cmaker.phi_b, regular)
        tmax = truncnorm.get_tmax(cmaker.phi_b)
        # the adjustment for NSHMP2014 is computed once per chunk, since
        # reading the fields of the contexts for each slice is slow
        adj = None
        if any(hasattr(gsim, 'weights_signs') for gsim in cmaker.gsims):
            adj = nga_west2_epistemic_adjustment(ctx['mag'], ctx['rrup'])
    for slc in gen_slices(0, n, SLICE_ROWS):
        with cmaker.poe_mon:
            ns = slc.stop - slc.start
            buf = numpy.empty((G, ns, M * L1), F32)
            truncnorm.compute_poes(mean_stdt, ll, cmaker.phi_b, tmax,
                                   *tabs, regular, slc.start, buf)
            for g, gsim in enumerate(cmaker.gsims):
                if regular[g]:
                    zero_weight(gsim, cmaker.imtls, L1, buf[g])
                    continue
                ms = mean_stdt[:2, g, :, slc]
                if cmaker.oq.af:  # amplification method
                    buf[g] = get_poes_site(ms, cmaker, ctx[slc])
                else:  # special cases
                    set_poes(gsim, ms, cmaker, ctx, buf[g], slc, adj)
            # poes of shape (n, L, G), as the consumers need; a view,
            # since a contiguous copy costs more than the strided access
            poes = buf.transpose(1, 2, 0)
        yield (poes,
               mean_stdt[0, :, :, slc],
               mean_stdt[1, :, :, slc],
               mean_stdt[2, :, :, slc],
               slc)
    #cs,ms,ps = ctx.nbytes/TWO20, mean_stdt.nbytes/TWO20, poes.nbytes/TWO20
    #print('C=%.1fM, mean_stds=%.1fM, poes=%.1fM, G=%d' % (cs, ms, ps, G))


def gen_poes(cmaker, ctx, dtype=F64):
    """
    :param ctx: a vectorized context (recarray) of size N
    :param dtype: the dtype of the yielded poes, F64 (default) or F32
    :yields: poes, mean, sigma, tau, ctxt with poes of shape (N, L, G)
    """
    ctx.mag = numpy.round(ctx.mag, 3)
    for mag in numpy.unique(ctx.mag):
        ctxt = ctx[ctx.mag == mag]
        cmaker.cfactor[0] += len(ctxt)
        for poes, mea, sig, tau, slc in gen_poes_by_mag(cmaker, ctxt):
            # NB: the poes are computed in float32, so the float64 copy
            # has the same numbers; it is needed by the code doing numpy
            # arithmetic on the poes, which would be float32 otherwise
            # and lose precision (see the disagg/case_5 test)
            if dtype is F64:  # a C-contiguous copy
                poes = poes.astype(F64, order='C')
            yield poes, mea, sig, tau, ctxt[slc]


def set_poes(gsim, mean_std, cmaker, ctx, out, slc, adj=None):
    """
    Calculate and return probabilities of exceedance (PoEs) of one or more
    intensity measure levels (IMLs) of one intensity measure type (IMT)
    for one or more pairs "site -- rupture".

    :param gsim:
        A GMPE instance
    :param mean_std:
        An array of shape (2, M, N) with mean and standard deviations
        for the sites and intensity measure types
    :param cmaker:
        The ContextMaker supplying the intensity levels and truncation
    :param ctx:
        A context array used by AvgPoeGMPE
    :param out:
        An array of PoEs of shape (N, L) to be filled
    :param slc:
        The slice of context rows matching mean_std and out
    :param adj:
        The epistemic adjustments of all the rows of ctx (NSHMP2014 only)
    :raises ValueError:
        If truncation level is not ``None`` and neither non-negative
        float number, and if ``imts`` dictionary contain wrong or
        unsupported IMTs (see :attr:`DEFINED_FOR_INTENSITY_MEASURE_TYPES`).
    """
    loglevels = cmaker.loglevels.array
    phi_b = cmaker.phi_b
    _M, L1 = loglevels.shape
    if hasattr(gsim, 'weights_signs'):  # for nshmp_2014, case_72
        weights, signs = zip(*gsim.weights_signs)
        truncnorm.get_mixture_poes(
            mean_std, loglevels, phi_b, weights,
            shifts=numpy.outer(signs, adj[slc]), out=out)
    elif hasattr(gsim, 'mixture_model'):
        truncnorm.get_mixture_poes(
            mean_std, loglevels, phi_b, gsim.mixture_model["weights"],
            factors=gsim.mixture_model["factors"], out=out)
    elif hasattr(gsim, 'weights'):  # avg_poe_gmpe
        cm = copy.copy(cmaker)
        cm.poe_mon = Monitor()  # avoid double counts
        cm.gsims = gsim.gsims
        avgs = []
        for poes, _mea, _sig, _tau, _ctx in gen_poes(cm, ctx[slc]):
            # poes has shape N, L, G
            avgs.append(poes @ gsim.weights)
        out[:] = numpy.concatenate(avgs)
    else:  # regular case
        truncnorm.get_poes(mean_std, loglevels, phi_b, out=out)
    zero_weight(gsim, cmaker.imtls, L1, out)
