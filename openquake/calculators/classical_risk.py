# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2014-2026 GEM Foundation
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
import numpy
from openquake.hazardlib.stats import compute_stats
from openquake.risklib import scientific
from openquake.calculators import base


F32 = numpy.float32


def classical_risk(riskinputs, oqparam, monitor):
    """
    Compute and return the average losses for each asset.

    :param riskinputs:
        :class:`openquake.risklib.riskinput.RiskInput` objects
    :param oqparam:
        input parameters
    :param monitor:
        :class:`openquake.baselib.performance.Monitor` instance
    """
    crmodel = base.read_crmodel(monitor, oqparam)
    result = dict(loss_curves=[])
    weights = oqparam._weights[:, -1]
    _statnames, stats = zip(*oqparam._stats)
    mon = monitor('getting hazard', measuremem=False)
    for ri in riskinputs:
        R = ri.hazard_getter.R
        with mon:
            haz = ri.hazard_getter.get_hazard()
        for taxo, asset_df in ri.asset_df.groupby('taxonomy'):
            # the assets with the same taxonomy have the same loss ratios and
            # PoEs, so it is enough to consider a single asset of value 1
            unit_df = asset_df[:1].copy()
            unit_df[[scientific.value_col(lt)
                     for lt in crmodel.loss_types]] = 1.
            outs = [crmodel.get_outputs(unit_df, haz[:, rlz])[0]
                    for rlz in range(R)]
            for li, lt in enumerate(crmodel.loss_types):
                curves = [out[lt][0] for out in outs]
                ratios = curves[0]['loss']
                poes = numpy.array([curve['poe'] for curve in curves])
                avgs = numpy.array([[scientific.average_loss(curve)]
                                    for curve in curves])
                result['loss_curves'].append(
                    (li, asset_df.ordinal.to_numpy(),
                     asset_df[scientific.value_col(lt)].to_numpy(), ratios,
                     (compute_stats(poes, stats, weights), poes),
                     (compute_stats(avgs, stats, weights), avgs)))
    return result


@base.calculators.add('classical_risk')
class ClassicalRiskCalculator(base.RiskCalculator):
    """
    Classical Risk calculator
    """
    core_task = classical_risk
    precalc = 'classical'
    accept_precalc = ['classical']

    def pre_execute(self):
        """
        Associate the assets to the sites and build the riskinputs.
        """
        oq = self.oqparam
        super().pre_execute()
        parent = self.datastore.parent
        if '_rates' in self.datastore or '_rates' in parent:
            self.full_lt = self.datastore['full_lt'].init()
            stats = list(oq.hazard_stats().items())
            oq._stats = stats
            oq._weights = self.full_lt.weights
            self.riskinputs = self.build_riskinputs()
            self.A = len(self.assetcol)
            self.L = len(self.crmodel.loss_types)
            self.S = len(oq.hazard_stats())
        else:
            self.full_lt = None

    def post_execute(self, result):
        """
        Saving loss curves in the datastore.

        :param result: aggregated result of the task classical_risk
        """
        curve_res = self.crmodel.get_curve_resolutions()
        # Reserve extra points only for curves that actually used a union.
        for li, _aids, _values, ratios, _poes, _avgs in result['loss_curves']:
            lt = self.crmodel.loss_types[li]
            curve_res[lt] = max(curve_res[lt], len(ratios))
        self.loss_curve_dt = scientific.build_loss_curve_dt(curve_res)

        # loss curves stats are generated always
        stats = list(self.oqparam.hazard_stats())
        self.store_curves(result['loss_curves'], 0, 'stats', stat=stats)
        self.datastore.set_attrs('loss_curves-stats', stat=stats)
        if self.R > 1:  # individual realizations saved only if many
            self.store_curves(result['loss_curves'], 1, 'rlzs',
                              rlz=numpy.arange(self.R))

    def store_curves(self, curves, idx, kind, **descr):
        """
        Store the datasets loss_curves-XXX and avg_losses-XXX

        :param curves: list of tuples (li, aids, values, ratios, poes, avgs)
        :param idx: index in poes and avgs, 0 for the stats, 1 for the rlzs
        :param kind: "stats" or "rlzs"
        :param descr: dictionary with the names of the statistics or the rlzs
        """
        [K] = map(len, descr.values())
        loss_curves = numpy.zeros((self.A, K), self.loss_curve_dt)
        avg_losses = numpy.zeros((self.A, K, self.L), F32)
        for li, aids, values, ratios, poes, avgs in curves:
            C = len(ratios)
            lc = loss_curves[self.crmodel.loss_types[li]]
            lc['losses'][aids, :, :C] = (values[:, None] * ratios)[:, None]
            lc['poes'][aids, :, :C] = poes[idx]
            for field in ('losses', 'poes'):  # pad the shorter curves
                lc[field][aids, :, C:] = numpy.nan
            avg_losses[aids, :, li] = values[:, None] * avgs[idx][:, 0]
        for li, lt in enumerate(self.crmodel.loss_types):
            name = f'avg_losses-{kind}/{lt}'
            self.datastore[name] = avg_losses[:, :, li]
            self.datastore.set_shape_descr(
                name, asset_id=self.assetcol['id'], **descr)
        self.datastore['loss_curves-' + kind] = loss_curves
