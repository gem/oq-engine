# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
# 
# Copyright (C) 2025, GEM Foundation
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
import numpy as np
from openquake.hazardlib import const
from openquake.hazardlib.gsim.macedo_2019 import CONSTANTS, get_sig
from openquake.hazardlib.valid import gsim, modified_gsim

from openquake.hazardlib.tests.gsim.utils import BaseGSIMTestCase

REGIONS = 'Global', 'Japan', 'New Zealand', 'South America', 'Taiwan'

BASE_GMM = gsim("AbrahamsonEtAl2015SInter")


def test_missing_sigma_components():
    prediction = {'sig': np.array([0.6]), 'tau': np.zeros(1),
                  'phi': np.zeros(1)}
    # Campbell2003 defines only the TOTAL sigma, so tau and phi must be 0
    base = gsim('Campbell2003')
    assert base.DEFINED_FOR_STANDARD_DEVIATION_TYPES == {const.StdDev.TOTAL}
    inputs = {'base': base, 'PGA': prediction, 'SA(1.0)': prediction}
    sigma, tau, phi = get_sig(CONSTANTS['sinter']['Global'], 'sinter',
                              0.52, inputs)
    assert sigma[0] > 0
    assert tau == phi == 0
    inputs['base'] = BASE_GMM
    _, tau, phi = get_sig(CONSTANTS['sinter']['Global'], 'sinter',
                          0.52, inputs)
    assert tau[0] > 0 and phi[0] > 0


class MacedoEtAl2019SInterTestCase(BaseGSIMTestCase):
    GSIM = modified_gsim(
        BASE_GMM,
        conditional_gmpe={"IA": {"gmpe": {"MacedoEtAl2019SInter": {}}}})

    def test_all(self):
        for region in REGIONS:
            dic = {"gmpe": {"MacedoEtAl2019SInter": {'region': region}}}
            self.GSIM = modified_gsim(BASE_GMM, conditional_gmpe={"IA": dic})
            self.check(f'MACEDO2019/{region.replace(" ", "")}.csv',
                       max_discrep_percentage=0.2,
                       std_discrep_percentage=0.1,
                       region=region)
