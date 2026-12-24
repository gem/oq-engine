# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2026 GEM Foundation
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

import unittest
import numpy
from openquake.baselib.general import DictArray
from openquake.hazardlib import valid
from openquake.hazardlib.contexts import ContextMaker
from openquake.hazardlib.contexts.magnitudes import (
    collapse_mags, cubature, get_poes_by_mag)
from openquake.hazardlib.geo import Point
from openquake.hazardlib.geo.nodalplane import NodalPlane
from openquake.hazardlib.mfd import TruncatedGRMFD
from openquake.hazardlib.pmf import PMF
from openquake.hazardlib.scalerel import WC1994
from openquake.hazardlib.site import Site, SiteCollection
from openquake.hazardlib.source.point import (
    PointSource, grid_point_sources)
from openquake.hazardlib.tom import PoissonTOM


def make_points(max_mag):
    npd = PMF([(.5, NodalPlane(0., 90., 0.)), (.5, NodalPlane(90., 45., 0.))])
    points = []
    for i in range(4):
        src = PointSource(
            str(i), '', 'Stable Shallow Crust',
            TruncatedGRMFD(4., max_mag, .1, 3., 1.), 2., WC1994(), 1.,
            PoissonTOM(1.), 0., 20., Point(.1 * (i % 2), .1 * (i // 2)),
            npd, PMF([(1., 10.)]))
        src.grp_id = 0
        points.append(src)
    return points


class CollapseMagsTestCase(unittest.TestCase):
    def setUp(self):
        self.sites = SiteCollection([
            Site(Point(lon, .3), vs30=vs30, vs30measured=False, z1pt0=50.,
                 z2pt5=1.) for lon in (.05, .3, .6, 1., 2.)
            for vs30 in (250., 760., 1100.)])
        self.cmaker = ContextMaker(
            'Stable Shallow Crust',
            [valid.gsim('BooreEtAl2014'), valid.gsim('AkkarEtAlRjb2014')],
            dict(imtls=DictArray({
                'PGA': numpy.logspace(-2, 0, 15),
                'SA(1.0)': numpy.logspace(-2, 0, 15)}),
                investigation_time=1.,
                pointsource_distance={'default': 0}))

    def get_rates(self, srcs):
        ctx = self.cmaker.from_srcs(srcs, self.sites)
        return self.cmaker.get_rmap(ctx).array, len(ctx)

    def test_collapse_mags(self):
        for spacing, max_mag in [(0, 7.), (45., 7.), (45., 6.)]:
            srcs = grid_point_sources(make_points(max_mag), spacing)
            exact, n_exact = self.get_rates(srcs)
            poes = get_poes_by_mag(srcs, self.sites, self.cmaker)
            collapse_mags(srcs, poes, self.cmaker, tol=.02)
            for src in srcs:
                dic = dict(src.get_annual_occurrence_rates())
                self.assertLess(len(src.mag_rates), len(dic) / 2)
                self.assertLessEqual(set(src.mag_rates), set(dic))
                self.assertGreater(min(src.mag_rates.values()), 0)
            rates, n = self.get_rates(srcs)
            self.assertLess(n, n_exact / 2)
            ok = exact > 1E-6
            err = numpy.abs(rates[ok] / exact[ok] - 1)
            self.assertLess(err.max(), .06)
            self.assertLess(numpy.median(err), .01)

    def test_few_mags(self):
        # the sources with few magnitudes are left untouched
        srcs = make_points(4.3)
        poes = get_poes_by_mag(srcs, self.sites, self.cmaker)
        collapse_mags(srcs, poes, self.cmaker, tol=.02)
        self.assertEqual(poes, {})
        self.assertFalse(any(hasattr(src, 'mag_rates') for src in srcs))

    def test_cubature(self):
        # a polynomial of degree 3 is integrated by few magnitudes
        x = numpy.linspace(0, 1, 20)
        poes = numpy.array([1 + c * x ** p for p in (1, 2, 3)
                            for c in (.1, 1., 10.)])
        rates = 10. ** -x
        new = cubature(poes, rates, 1E-6)
        self.assertLess((new > 0).sum(), 8)
        self.assertTrue((new >= 0).all())
        numpy.testing.assert_allclose(poes @ new, poes @ rates, rtol=1E-6)
