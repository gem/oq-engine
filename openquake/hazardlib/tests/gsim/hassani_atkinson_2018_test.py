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

import os
import numpy as np

from openquake.hazardlib.contexts import RuptureContext, simple_cmaker
from openquake.hazardlib.gsim.hassani_atkinson_2018 import (
    HassaniAtkinson2018)
from openquake.hazardlib.imt import SA
from openquake.hazardlib.tests.gsim.mgmpe.dummy import new_ctx
from openquake.hazardlib.tests.gsim.utils import BaseGSIMTestCase


PATH_ADJ_FILE = os.path.join(os.path.dirname(__file__),'..', '..', 'gsim',
                             'ha18_gamma_cal',
                             'hassani_atkinson_2018_gamma_cal.txt')

# Ratio of gamma adjusted/non-adjusted
EXP_RATIOS = np.array([[[0.60353158, 0.36510667, 0.22190987],
                        [0.78351984, 0.61489249, 0.48504756],
                        [0.84070221, 0.70717065, 0.59508755]]])


class HassaniAtkinson2018Test(BaseGSIMTestCase):
    GSIM_CLASS = HassaniAtkinson2018

    def test_mean(self):
        # Verification tables created using the .xls spreadsheet provided as an
        # electronic supplement to the BSSA paper
        self.check('HA18/HA18_MEAN_K_0pt03s_Ds_20bar.csv',
                   max_discrep_percentage=0.1, kappa0=0.03, d_sigma=20)

    def test_site_term_vs30_dependence(self):
        # The reference CSV only covers Vs30 = Vref = 760, where the
        # Seyhan-Stewart site term is zero. Previously the rock term (log10
        # cm/s^2) and the site term (ln) were added before a common x ln(10)
        # conversion, so the site term was scaled by ln(10) and the site-term
        # input pga_rock was taken as exp(log10 value). Check SA(1.0) at
        # M7 / Rrup 10 / kappa0=0.03 / d_sigma=20: ln-mean at Vs30=200 should
        # match the paper formula (rock + ln site term), and the ln-mean
        # should be monotonically decreasing in Vs30.
        gsim = HassaniAtkinson2018(d_sigma=20.0, kappa0=0.03)
        ctx = RuptureContext()
        ctx.mag = np.array([7.0])
        ctx.rake = np.array([0.0])
        ctx.rrup = np.array([10.0])
        ctx.hypo_depth = np.array([10.0])
        ctx.sids = np.array([0])

        def ln_mean(vs30):
            ctx.vs30 = np.array([float(vs30)])
            mean = np.zeros((1, 1))
            z = np.zeros_like(mean)
            gsim.compute(ctx, [SA(1.0)], mean, z.copy(), z.copy(), z.copy())
            return float(mean[0, 0])

        self.assertAlmostEqual(ln_mean(200), -2.606, places=2)
        values = [ln_mean(v) for v in (200, 400, 760, 1000, 1500)]
        self.assertTrue(all(a > b for a, b in zip(values, values[1:])),
                        f'SA(1.0) ln-mean not monotonic in Vs30: {values}')
        

class HassaniAtkinson2018TestGammaAdjustment(BaseGSIMTestCase):
    """
    Test the file-dependent anelastic attenuation (gamma) adjustment.
    """
    def test_gamma_adj(self):

        # Create GMMs
        gmm_ori = HassaniAtkinson2018(d_sigma=100, kappa0=0.02)
        gmm_adj = HassaniAtkinson2018(d_sigma=100, kappa0=0.02, gamma_fle=PATH_ADJ_FILE)

        # Make the ctxs
        imts = ["PGA", 'SA(1.0)', 'SA(2.0)']
        cmaker_ori = simple_cmaker([gmm_ori], imts) # Mags set to Mw 6 by default
        ctx_ori = new_ctx(cmaker_ori, 3)
        ctx_ori.rrup = np.array([50., 100., 150])
        ctx_ori.vs30 = np.array([800., 400., 200.])
        mean_ori, _, _, _ = cmaker_ori.get_mean_stds([ctx_ori])

        cmaker_adj = simple_cmaker([gmm_adj], imts) # Mags set to Mw 6 by default
        ctx_adj = new_ctx(cmaker_adj, 3)
        ctx_adj.rrup = np.array([50., 100., 150])
        ctx_adj.vs30 = np.array([800., 400., 200.])
        mean_adj, _, _, _ = cmaker_adj.get_mean_stds([ctx_adj])

        # Check ratio of adjusted/original is correct
        ratio = np.exp(mean_adj)/np.exp(mean_ori) 
        np.testing.assert_allclose(ratio, EXP_RATIOS, rtol=1e-6)