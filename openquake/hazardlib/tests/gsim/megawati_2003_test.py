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

import unittest
import numpy as np

from openquake.hazardlib.contexts import RuptureContext
from openquake.hazardlib.gsim.megawati_2003 import (
    MegawatiEtAl2003, _get_azimuth_correction)
from openquake.hazardlib.imt import PGA
from openquake.hazardlib.tests.gsim.utils import BaseGSIMTestCase


class Megawati2003TestCase(BaseGSIMTestCase):
    GSIM_CLASS = MegawatiEtAl2003

    def test_all(self):
        # built with utils/build_vtable MegawatiEtAl2003
        self.check('MW13/MegawatiEtAl2003.csv', max_discrep_percentage=1.0)


class Megawati2003AzimuthCorrectionTestCase(unittest.TestCase):
    # The azimuth correction must be element-wise over sites; previously
    # np.max collapsed both terms and all sites into a single scalar, so
    # every site in a multi-site batch received the global maximum.
    def test_elementwise_over_sites(self):
        coe = MegawatiEtAl2003.COEFFS[PGA()]
        az = np.array([0.0, 45.0, 90.0])
        corr = _get_azimuth_correction(coe, az)
        expected = np.array([0.0, np.log(coe['a5']), 0.0])
        np.testing.assert_allclose(corr, expected, rtol=1e-12)

    def test_batch_matches_single_site(self):
        # Site at 45 deg must give the same mean whether queried alone or
        # together with a site at 90 deg.
        gsim = MegawatiEtAl2003()
        for ctx, idx in (
                (self._ctx(np.array([45.0])), 0),
                (self._ctx(np.array([45.0, 90.0])), 0)):
            mean = np.zeros((1, len(ctx.azimuth)))
            z = np.zeros_like(mean)
            gsim.compute(ctx, [PGA()], mean, z.copy(), z.copy(), z.copy())
            if idx == 0 and len(ctx.azimuth) == 1:
                single = float(mean[0, 0])
            else:
                batched = float(mean[0, 0])
        self.assertAlmostEqual(single, batched, places=12)

    @staticmethod
    def _ctx(azimuth):
        ctx = RuptureContext()
        ctx.mag = np.full_like(azimuth, 6.0)
        ctx.rake = np.zeros_like(azimuth)
        ctx.rhypo = np.full_like(azimuth, 200.0)
        ctx.azimuth = azimuth
        ctx.sids = np.arange(len(azimuth))
        return ctx
