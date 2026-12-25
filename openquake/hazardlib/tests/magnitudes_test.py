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
from unittest import mock
import numpy
from openquake.baselib.general import DictArray
from openquake.hazardlib import valid
from openquake.hazardlib.contexts import ContextMaker
from openquake.hazardlib.contexts import magnitudes
from openquake.hazardlib.calc.filters import split_source
from openquake.hazardlib.geo import Line, Point
from openquake.hazardlib.geo.nodalplane import NodalPlane
from openquake.hazardlib.mfd import TruncatedGRMFD
from openquake.hazardlib.pmf import PMF
from openquake.hazardlib.scalerel import WC1994
from openquake.hazardlib.site import Site, SiteCollection
from openquake.hazardlib.source.complex_fault import ComplexFaultSource
from openquake.hazardlib.source.simple_fault import SimpleFaultSource
from openquake.hazardlib.source.point import (
    PointSource, grid_point_sources)
from openquake.hazardlib.tom import NegativeBinomialTOM, PoissonTOM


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


def make_faults(max_mag):
    mfd = TruncatedGRMFD(5., max_mag, .1, 3., 1.)
    simple = SimpleFaultSource(
        'S', '', 'Stable Shallow Crust', mfd, 3., WC1994(), 1.5,
        PoissonTOM(1.), 0., 15., Line([Point(0., 0.), Point(.6, .5)]), 45., 0.)
    edges = [Line([Point(0., 0., 5.), Point(.6, .5, 5.)]),
             Line([Point(.1, -.1, 20.), Point(.7, .4, 20.)])]
    complex_ = ComplexFaultSource(
        'C', '', 'Stable Shallow Crust', mfd, 3., WC1994(), 1.5,
        PoissonTOM(1.), edges, 90.)
    return [simple, complex_]


class RoundMagsTestCase(unittest.TestCase):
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

    def check(self, srcs, step):
        # returns the errors on the rates after rounding the magnitudes
        exact, n_exact = self.get_rates(srcs)
        magnitudes.round_sources(srcs, magnitudes.POINTS, step)
        rates, n = self.get_rates(srcs)
        self.assertLess(n, n_exact / 2)
        ok = exact > 1E-6
        return rates[ok] / exact[ok] - 1

    def test_precision(self):
        # for point sources and for collapsed point sources
        for spacing in (0, 45.):
            for step, median, p95 in [(.3, .01, .04), (.5, .03, .08)]:
                srcs = grid_point_sources(make_points(7.), spacing)
                err = numpy.abs(self.check(srcs, step))
                self.assertLess(numpy.median(err), median)
                self.assertLess(numpy.percentile(err, 95), p95)
                for src in srcs:
                    mags = [m for m, _ in src.get_annual_occurrence_rates()]
                    self.assertLessEqual(set(src.mag_rates), set(mags))

                # without correcting the rates the hazard is overestimated
                srcs = grid_point_sources(make_points(7.), spacing)
                with mock.patch.object(magnitudes, 'RATE_SLOPE', 0):
                    err0 = self.check(srcs, step)
                self.assertGreater(err0.mean(), 0)
                self.assertGreater(numpy.median(err0), 2 * numpy.median(err))

    def test_round_mags(self):
        pairs = [(4.05 + .1 * i, 10. ** -i) for i in range(28)]
        self.assertEqual(magnitudes.round_mags(pairs, .1), dict(pairs))
        for step, n in [(.2, 14), (.3, 10), (.5, 6), (10., 1)]:
            dic = magnitudes.round_mags(pairs, step)
            self.assertEqual(len(dic), n)
            self.assertLessEqual(set(dic), set(dict(pairs)))

    def test_ignored(self):
        # nothing to round
        srcs = make_points(4.1)
        magnitudes.round_sources(srcs, magnitudes.POINTS, .3)
        self.assertFalse(any(hasattr(src, 'mag_rates') for src in srcs))

        # sources modified by the uncertainties and non-Poissonian
        srcs = make_points(7.)
        srcs[0].bysrc_unc = True
        srcs[1].temporal_occurrence_model = NegativeBinomialTOM(1., 1., 1.)
        magnitudes.round_sources(srcs, magnitudes.POINTS, .3)
        self.assertEqual([hasattr(src, 'mag_rates') for src in srcs],
                         [False, False, True, True])

    def test_abrupt_change(self):
        # the magnitudes are not merged if the number of ruptures changes
        # abruptly, as it happens for the subduction interfaces
        pairs = [(7.7, .4), (7.8, .3), (7.9, .2), (8., .1)]
        rnd = magnitudes.round_mags
        self.assertEqual(list(rnd(pairs, .5)), [7.8])
        self.assertEqual(list(rnd(pairs, .5, [1300, 1200, 1100, 1000])), [7.8])
        dic = rnd(pairs, .5, [1300, 1200, 1100, 400])
        self.assertEqual(list(dic), [7.8, 8.])
        self.assertEqual(dic[8.], .1)

        # in a small fault the largest ruptures fit in few positions
        src = make_faults(7.5)[0]
        [new] = magnitudes.round_sources([src], magnitudes.FAULTS, .3)
        src.count_ruptures()
        new.count_ruptures()
        kept = dict(zip(new.get_mags(), new._nr))
        for (mag, rate), n in zip(src.get_annual_occurrence_rates(), src._nr):
            near = min(kept, key=lambda m: abs(m - mag))
            self.assertLess(max(n, kept[near]) / min(n, kept[near]), 2.5)

    def test_faults(self):
        for src in make_faults(7.):
            nrup = src.num_ruptures
            pairs = src.get_annual_occurrence_rates()
            exact, n_exact = self.get_rates(split_source(src))
            [new] = magnitudes.round_sources([src], magnitudes.FAULTS, .3)
            # the original source is not modified
            self.assertEqual(src.get_annual_occurrence_rates(), pairs)
            self.assertEqual(src.num_ruptures, nrup)
            # the ruptures are counted again
            self.assertEqual(new.num_ruptures, len(list(new.iter_ruptures())))
            self.assertEqual(new.num_ruptures, sum(
                s.num_ruptures for s in split_source(new)))
            self.assertLess(new.num_ruptures, nrup / 2)
            rates, n = self.get_rates(split_source(new))
            self.assertLess(n, n_exact / 2)
            ok = exact > 1E-5  # return periods below 100,000 years
            err = numpy.abs(rates[ok] / exact[ok] - 1)
            self.assertLess(numpy.median(err), .015)
            self.assertLess(numpy.percentile(err, 95), .03)
            # the width is at most MAX_FAULT_STEP
            [new5] = magnitudes.round_sources([src], magnitudes.FAULTS, .5)
            self.assertEqual(new5.get_annual_occurrence_rates(),
                             new.get_annual_occurrence_rates())
            # the small magnitudes are discarded before the rounding
            [new6] = magnitudes.round_sources(
                [src], magnitudes.FAULTS, .3, min_mag=6.)
            self.assertGreaterEqual(new6.get_mags()[0], 6.)

    def test_ignored_faults(self):
        # modified by the uncertainties, non-Poissonian, few magnitudes, points
        srcs = make_faults(7.) + make_faults(5.1)[:1] + make_points(7.)[:1]
        srcs[0].bysrc_unc = True
        srcs[1].temporal_occurrence_model = NegativeBinomialTOM(1., 1., 1.)
        news = magnitudes.round_sources(srcs, magnitudes.FAULTS, .3)
        for src, new in zip(srcs, news):
            self.assertIs(src, new)
