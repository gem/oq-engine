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
    result = dict(loss_curves=[], stat_curves=[])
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
                poes_stats = compute_stats(poes, stats, weights)
                avg_stats = compute_stats(avgs, stats, weights)[:, 0]
                values = asset_df[scientific.value_col(lt)]
                for aid, value in zip(asset_df.ordinal, values):
                    losses = ratios * value
                    result['stat_curves'].append(
                        (li, aid, losses, poes_stats, avg_stats * value))
                    if R > 1:  # else the realization is the same as the mean
                        result['loss_curves'].extend(
                            (li, rlz, aid, (losses, poes[rlz], avg * value))
                            for rlz, [avg] in enumerate(avgs))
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
        ltypes = self.crmodel.loss_types
        # Reserve extra points only for curves that actually used a union.
        for li, _a, losses, _poes, _avg in result['stat_curves']:
            lt = ltypes[li]
            curve_res[lt] = max(curve_res[lt], len(losses))
        self.loss_curve_dt = scientific.build_loss_curve_dt(
            curve_res, insurance_losses=False)

        # loss curves stats are generated always
        stats = list(self.oqparam.hazard_stats())
        stat_curves = numpy.zeros((self.A, self.S), self.loss_curve_dt)
        avg_losses = numpy.zeros((self.A, self.S, self.L), F32)
        for li, a, losses, statpoes, statloss in result['stat_curves']:
            stat_curves_lt = stat_curves[ltypes[li]]
            for s in range(self.S):
                avg_losses[a, s, li] = statloss[s]
                base.set_array(stat_curves_lt['poes'][a, s], statpoes[s])
                base.set_array(stat_curves_lt['losses'][a, s], losses)
        for li, lt in enumerate(ltypes):
            self.datastore['avg_losses-stats/' + lt] = avg_losses[:, :, li]
            self.datastore.set_shape_descr(
                'avg_losses-stats/' + lt,
                asset_id=self.assetcol['id'], stat=stats)
        self.datastore['loss_curves-stats'] = stat_curves
        self.datastore.set_attrs('loss_curves-stats', stat=stats)

        if self.R > 1:  # individual realizations saved only if many
            loss_curves = numpy.zeros((self.A, self.R), self.loss_curve_dt)
            avg_losses = numpy.zeros((self.A, self.R, self.L), F32)
            for li, r, a, (losses, poes, avg) in result['loss_curves']:
                lc = loss_curves[a, r][ltypes[li]]
                avg_losses[a, r, li] = avg
                base.set_array(lc['losses'], losses)
                base.set_array(lc['poes'], poes)
            for li, lt in enumerate(ltypes):
                self.datastore['avg_losses-rlzs/' + lt] = avg_losses[:, :, li]
                self.datastore.set_shape_descr(
                    'avg_losses-rlzs/' + lt,
                    asset_id=self.assetcol['id'], rlz=numpy.arange(self.R))
            self.datastore['loss_curves-rlzs'] = loss_curves
