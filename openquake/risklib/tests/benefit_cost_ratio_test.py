# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2010-2026 GEM Foundation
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

import unittest

import numpy
import pandas
from openquake.baselib.general import DictArray
from openquake.risklib import scientific
from openquake.risklib.riskmodels import RiskModel


class RiskCommonTestCase(unittest.TestCase):

    def test_compute_bcr(self):
        # numbers are proven to be correct
        eal_orig = 0.00838
        eal_retrofitted = 0.00587
        retrofitting_cost = 0.1
        interest = 0.05
        life_expectancy = 40
        expected_result = 0.43405

        result = scientific.bcr(
            eal_orig, eal_retrofitted, interest,
            life_expectancy, 1, retrofitting_cost)
        self.assertAlmostEqual(result, expected_result, delta=2e-5)

    def test_annual_loss(self):
        vf = scientific.VulnerabilityFunction(
            'original', 'PGA', [0.1, 0.2, 0.4], [0.1, 0.3, 0.6])
        vf.retro = scientific.VulnerabilityFunction(
            'retro', 'PGA', [0.1, 0.2, 0.4], [0.05, 0.15, 0.3])
        vf.init()
        vf.retro.init()
        imls = DictArray({'PGA': vf.mean_imls()})
        rates = numpy.array([0.08, 0.05, 0.02, 0.005])
        assets = pandas.DataFrame({'value-structural': [100., 200.],
                                   'retrofitted': [10., 20.]})
        rm = RiskModel('classical_bcr', 'taxo',
                       {'groundshaking': {'structural': vf}},
                       lrem_steps_per_interval=5, hazard_imtls=imls,
                       interest_rate=0.05, asset_life_expectancy=40.)
        # Integrate the one-year loss exceedance probabilities directly.
        annual_losses = []
        for func, ratios in [(vf, rm.loss_ratios_orig['structural']),
                             (vf.retro, rm.loss_ratios_retro['structural'])]:
            lrem = func.loss_ratio_exceedance_matrix(ratios)
            loss_rates = lrem @ -numpy.diff(rates)
            annual_losses.append(numpy.trapezoid(
                -numpy.expm1(-loss_rates), ratios))
        orig, retro = annual_losses
        bcr = ((orig - retro) * (1 - numpy.exp(-0.05 * 40)) / 0.05
               * 100 / 10)
        for htime in (1., 50.):
            rm.investigation_time = htime
            hazard = -numpy.expm1(-rates * htime)
            for rtime in (None, 1., 10., 50.):
                with self.subTest(htime=htime, rtime=rtime):
                    rm.risk_investigation_time = rtime
                    result = rm.classical_bcr(
                        'groundshaking', 'structural', assets, hazard)
                    numpy.testing.assert_allclose(
                        result, [(orig, retro, bcr)] * 2, rtol=1e-12)
