# The Hazard Library
# Copyright (C) 2013-2026 GEM Foundation
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as
# published by the Free Software Foundation, either version 3 of the
# License, or (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>

import numpy as np
from openquake.hazardlib.gsim.hong_goda_2007 import HongGoda2007
from openquake.hazardlib.gsim.atkinson_boore_2006 import (
    _compute_non_linear_slope)
from openquake.hazardlib.tests.gsim.utils import BaseGSIMTestCase


MAX_DISCREP = 0.1


class HongGoda2007TestCase(BaseGSIMTestCase):
    """
    Test tables generated from implementation (circular). Verified against
    images in paper
    """
    GSIM_CLASS = HongGoda2007

    def test_vs30_boundary(self):
        coeffs = {'b1': -0.6, 'b2': -0.3}
        result = _compute_non_linear_slope(
            np.array([179.999, 180., 180.001]), coeffs)
        np.testing.assert_allclose(result, [-0.6, -0.6, -0.6], atol=1e-5)

    def test_all(self):
        self.check("hg2007/HONG_GODA_2007_MEAN.csv",
                   "hg2007/HONG_GODA_2007_INTRA_STDDEV.csv",
                   "hg2007/HONG_GODA_2007_INTER_STDDEV.csv",
                   "hg2007/HONG_GODA_2007_TOTAL_STDDEV.csv",
                   max_discrep_percentage=MAX_DISCREP)
