# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2021 GEM Foundation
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

import numpy as np
from openquake.hazardlib.gsim.boore_2014 import BooreEtAl2014
from openquake.hazardlib.gsim.yenier_atkinson_2015 import (
    YenierAtkinson2015BSSA as _YA15, get_fs_SeyhanStewart2014)
from openquake.hazardlib.imt import PGA, SA
from openquake.hazardlib.contexts import RuptureContext, get_mean_stds
from openquake.hazardlib.tests.gsim.utils import BaseGSIMTestCase


class YenierAtkinson2015BSSA(BaseGSIMTestCase):

    GSIM_CLASS = _YA15

    def test_mean(self):
        # no error if truncation_level=0
        self.check('YA15/ya15_mean_cena.csv', max_discrep_percentage=0.3,
                   truncation_level=0)

    def test_error(self):
        dt = [('hypo_depth', '<f8'), ('mag', '<f8'), ('vs30', '<f8'),
              ('rrup', '<f8'), ('sids', '<u4')]
        ctx = np.array(
            [(10., 4., 760., 1.00, 0),
             (10., 4., 760., 1.26, 1)], dt).view(np.recarray)
        gsim = self.GSIM_CLASS()

        with self.assertRaises(ValueError):  # Total StdDev is zero
            get_mean_stds(gsim, ctx, [PGA()], truncation_level=3)

    def test_pga_on_rock_uses_pga_coeffs(self):
        # _get_mean_on_soil must evaluate PGA-on-rock with PGA coefficients,
        # not with the current IMT's coefficients. We exploit Seyhan-Stewart
        # (2014): at Vs30 = Vref = 760 the site term is zero, so a standalone
        # PGA prediction at Vs30 = 760 equals the internal PGA-on-rock value
        # that the SA(T) site term must consume at any Vs30.
        gsim = _YA15()
        ctx_rock = RuptureContext()
        ctx_rock.mag = np.array([6.0])
        ctx_rock.rake = np.array([0.0])
        ctx_rock.rrup = np.array([20.0])
        ctx_rock.hypo_depth = np.array([10.0])
        ctx_rock.vs30 = np.array([760.0])
        ctx_rock.sids = np.array([0])
        pga_mean = np.zeros((1, 1))
        z = np.zeros_like(pga_mean)
        gsim.compute(ctx_rock, [PGA()], pga_mean,
                     z.copy(), z.copy(), z.copy())
        pga_rock = np.exp(pga_mean[0, 0])

        ctx_soil = RuptureContext()
        ctx_soil.mag = ctx_rock.mag
        ctx_soil.rake = ctx_rock.rake
        ctx_soil.rrup = ctx_rock.rrup
        ctx_soil.hypo_depth = ctx_rock.hypo_depth
        ctx_soil.vs30 = np.array([300.0])
        ctx_soil.sids = ctx_rock.sids
        sa_mean_soil = np.zeros((1, 1))
        sa_mean_rock = np.zeros((1, 1))
        gsim.compute(ctx_soil, [SA(1.0)], sa_mean_soil,
                     z.copy(), z.copy(), z.copy())
        gsim.compute(ctx_rock, [SA(1.0)], sa_mean_rock,
                     z.copy(), z.copy(), z.copy())
        site_term = sa_mean_soil[0, 0] - sa_mean_rock[0, 0]

        boore = BooreEtAl2014()
        expected = get_fs_SeyhanStewart2014(
            boore.COEFFS[SA(1.0)], SA(1.0),
            np.array([pga_rock]), ctx_soil.vs30)[0]
        self.assertAlmostEqual(site_term, expected, places=6)
