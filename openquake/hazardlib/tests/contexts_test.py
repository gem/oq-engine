# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2019, GEM Foundation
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

import os
import copy
import unittest
from types import SimpleNamespace
from unittest import mock
import numpy

from openquake.baselib.general import DictArray, gettemp
from openquake.baselib.performance import Monitor
from openquake.hazardlib import site, contexts, truncnorm
from openquake.hazardlib.contexts import computer
from openquake.hazardlib.pmf import PMF
from openquake.hazardlib.const import TRT
from openquake.hazardlib.tom import PoissonTOM
from openquake.hazardlib.contexts import ContextMaker
from openquake.hazardlib.contexts.maker import concat
from openquake.hazardlib.contexts.collapse import collapse_ctx
from openquake.hazardlib.contexts.point import (
    count_levels, count_psdist, estimate_nctxs)
from openquake.hazardlib import valid
from openquake.hazardlib.geo.surface import SimpleFaultSurface as SFS
from openquake.hazardlib.source.multi_fault import save_and_split
from openquake.hazardlib.source.rupture import \
    get_planar, NonParametricProbabilisticRupture as NPPR
from openquake.hazardlib.geo import Line, Point, Polygon
from openquake.hazardlib.geo.surface.multi import build_secparams
from openquake.hazardlib.site import Site, SiteCollection
from openquake.hazardlib.source import PointSource, AreaSource
from openquake.hazardlib.source.point import grid_point_sources
from openquake.hazardlib.calc.filters import (
    IntegrationDistance, get_distances, split_source)
from openquake.hazardlib.mfd import ArbitraryMFD, TruncatedGRMFD
from openquake.hazardlib.scalerel import WC1994, PointMSR
from openquake.hazardlib.geo.nodalplane import NodalPlane
from openquake.hazardlib.geo.surface.planar import (
    get_distances_planar, build_planar)
from openquake.hazardlib.sourceconverter import SourceConverter
from openquake.hazardlib.nrml import to_python
from openquake.hazardlib.gsim import kuehn_2020
from openquake.hazardlib.gsim.abrahamson_2014 import AbrahamsonEtAl2014
from openquake.hazardlib.gsim.boore_2014 import BooreEtAl2014
from openquake.hazardlib.gsim.campbell_bozorgnia_2014 import (
    CampbellBozorgnia2014)
from openquake.hazardlib.gsim.mgmpe.modifiable_gmpe import ModifiableGMPE
from openquake.hazardlib.gsim_lt import GsimLogicTree
from openquake.qa_tests_data import mosaic
from openquake.commonlib import readinput
from openquake.hazardlib.cmakers import get_cmakers
from openquake.hazardlib.source_reader import (
    get_bset_values, modified_groups)

PLOTTING = False
aac = numpy.testing.assert_allclose
tom = PoissonTOM(50.)
JOB = os.path.join(os.path.dirname(__file__), 'data/context/job.ini')
BASE_PATH = os.path.dirname(__file__)


def rms(delta):
    return numpy.sqrt((delta**2).sum())


def set_msparams(src, sectiondict):
    secparams = build_secparams(sectiondict.values())
    src.set_msparams(secparams, ry0=True)


class ContextImportsTestCase(unittest.TestCase):
    def test_public_imports(self):
        from openquake.hazardlib.contexts import maker, rupture

        self.assertIs(ContextMaker, maker.ContextMaker)
        self.assertIs(contexts.RuptureContext, rupture.RuptureContext)


class ClosestPointOnTheRuptureTestCase(unittest.TestCase):

    def setUp(self):

        # Create surface
        trc = Line([Point(0.0, 0.0), Point(0.5, 0.0)])
        usd = 0.0
        lsd = 20.0
        dip = 90.0
        spc = 2.5
        self.srfc1 = SFS.from_fault_data(trc, usd, lsd, dip, spc)

        # Create surface
        trc = Line([Point(0.0, 0.0), Point(0.5, 0.0)])
        usd = 0.0
        lsd = 20.0
        dip = 20.0
        spc = 2.5
        self.srfc2 = SFS.from_fault_data(trc, usd, lsd, dip, spc)

    def test_simple_fault_surface_vertical(self):

        # Create the rupture
        mag = 10.0
        rake = 90.0
        trt = TRT.ACTIVE_SHALLOW_CRUST
        hypoc = Point(0.25, 0.0, 5)
        pmf = PMF([(0.8, 0), (0.2, 1)])
        rup = NPPR(mag, rake, trt, hypoc, self.srfc1, pmf)

        # Compute distances
        param = 'clon_clat'
        sites = SiteCollection([Site(Point(0.25, -0.1, 0.0)),
                                Site(Point(-0.1, 0.0, 0.0))])
        dsts = get_distances(rup, sites, param)
        # Public 'clon_clat' is (N, 2); internal 'clon_clat_cdep' is (N, 3).
        self.assertEqual(dsts.shape, (2, 2))
        dsts_with_dep = get_distances(rup, sites, 'clon_clat_cdep')
        self.assertEqual(dsts_with_dep.shape, (2, 3))

        # Check first point
        msg = 'The longitude of the first point is wrong'
        self.assertTrue(abs(dsts[0, 0]-0.25) < 1e-2, msg)
        msg = 'The latitude of the first point is wrong'
        self.assertTrue(abs(dsts[0][1]-0.0) < 1e-2, msg)

        # Check second point
        msg = 'The longitude of the second point is wrong'
        self.assertTrue(abs(dsts[1, 0]-0.0) < 1e-2, msg)
        msg = 'The latitude of the second point is wrong'
        self.assertTrue(abs(dsts[1][1]-0.0) < 1e-2, msg)

    def test_simple_fault_surface_almost_flat(self):

        # Create the rupture
        mag = 10.0
        rake = 90.0
        trt = TRT.ACTIVE_SHALLOW_CRUST
        hypoc = Point(0.25, 0.0, 5)
        pmf = PMF([(0.8, 0), (0.2, 1)])
        rup = NPPR(mag, rake, trt, hypoc, self.srfc2, pmf)

        # Compute distances
        param = 'clon_clat'
        sites = SiteCollection([Site(Point(0.25, -0.6, 0.0))])
        dsts = get_distances(rup, sites, param)

        # Check first point
        msg = 'The longitude of the first point is wrong'
        self.assertTrue(abs(dsts[0, 0]-0.25) < 1e-2, msg)
        msg = 'The latitude of the first point is wrong'
        self.assertTrue(abs(dsts[0][1]+0.4859) < 1e-2, msg)

    def test_point_surface(self):

        sid = 0
        name = 'test'
        trt = TRT.ACTIVE_SHALLOW_CRUST
        mfd = ArbitraryMFD([7.0], [1.])
        rms = 2.5
        msr = WC1994()
        rar = 1.0
        tom = PoissonTOM(1.)
        usd = 0.0
        lsd = 20.0
        loc = Point(0.0, 0.0)
        npd = PMF([(1.0, NodalPlane(90., 90., 90.))])
        hyd = PMF([(1.0, 10.)])
        src = PointSource(sid, name, trt, mfd, rms, msr, rar, tom, usd, lsd,
                          loc, npd, hyd)
        rups = [r for r in src.iter_ruptures()]

        # Compute distances
        param = 'clon_clat'
        sites = SiteCollection([Site(Point(0.0, 0.0, 0.0)),
                                Site(Point(-0.2, 0.0, 0.0))])
        dsts = get_distances(rups[0], sites, param)

        # Check first point
        msg = 'The longitude of the first point is wrong'
        self.assertTrue(abs(dsts[0, 0]-0.0) < 1e-2, msg)
        msg = 'The latitude of the first point is wrong'
        self.assertTrue(abs(dsts[0, 1]-0.0) < 1e-2, msg)

        # Check second point
        msg = 'The longitude of the second point is wrong'
        self.assertTrue(abs(dsts[1, 0]+0.1666) < 1e-2, msg)
        msg = 'The latitude of the second point is wrong'
        self.assertTrue(abs(dsts[1, 1]-0.0) < 1e-2, msg)


class GetCtxs01TestCase(unittest.TestCase):
    """
    Test for calculation of distances with caching
    """
    def setUp(self):
        # Set paths
        path = '../../qa_tests_data/classical/case_75/ruptures_0.xml'
        rup_path = os.path.join(BASE_PATH, path)
        path = '../../qa_tests_data/classical/case_75/ruptures_0_sections.xml'
        geom_path = os.path.join(BASE_PATH, path)

        # Create source
        sc = SourceConverter(investigation_time=1, rupture_mesh_spacing=2.5)
        ssm = to_python(rup_path, sc)
        geom = to_python(geom_path, sc)
        self.src = ssm[0][0]
        save_and_split([self.src], geom.sections, gettemp(suffix='.hdf5'))
        set_msparams(self.src, geom.sections)

        # Create site-collection
        site = Site(Point(0.05, 0.2), vs30=760, z1pt0=30, z2pt5=0.5,
                    vs30measured=True)
        self.sitec = SiteCollection([site])

        # Create the context maker
        gmm = AbrahamsonEtAl2014()
        param = dict(imtls={'PGA': []})
        cm = ContextMaker('*', [gmm], param)

        # extract magnitude 7 context
        ctx = list(cm.get_ctxs(self.src, self.sitec))[-1]
        self.ctx = ctx[ctx.mag == 7.0]

        # extract magnitude 7 rupture
        [self.rup] = [rup for rup in self.src.iter_ruptures() if rup.mag == 7.]

    def test_section_cache_sites(self):
        # Both collections have site ID 0, at different coordinates.
        other = SiteCollection([
            Site(Point(.4, .1), vs30=760, z1pt0=30, z2pt5=.5,
                 vs30measured=True)])
        cm = contexts.simple_cmaker([AbrahamsonEtAl2014()], ['PGA'])
        original = concat(list(cm.get_ctxs(self.src, self.sitec)))
        clone = cm.copy()
        list(clone.get_ctxs(self.src, self.sitec))
        self.assertIs(clone.dparam, cm.dparam)
        moved = concat(list(clone.get_ctxs(self.src, other)))
        self.assertIsNot(clone.dparam, cm.dparam)
        fresh = contexts.simple_cmaker([AbrahamsonEtAl2014()], ['PGA'])
        expected = concat(list(fresh.get_ctxs(self.src, other)))
        numpy.testing.assert_array_equal(moved.rrup, expected.rrup)
        again = concat(list(cm.get_ctxs(self.src, self.sitec)))
        numpy.testing.assert_array_equal(again.rrup, original.rrup)

    def test_collapse_tiles(self):
        # the multifault distances are cached on all the sites, so they
        # must be looked up by position when _collapse_by_mag uses tiles
        sitec = SiteCollection([
            Site(Point(x, .1), vs30=760, z1pt0=30, z2pt5=.5,
                 vs30measured=True) for x in numpy.linspace(-.5, .5, 50)])
        self.src.id = 1
        out = []
        for pairs in (5_000_000, 50):  # one tile and many tiles
            with mock.patch.object(contexts.maker, 'COLLAPSE_PAIRS', pairs):
                cm = ContextMaker('*', [AbrahamsonEtAl2014()], dict(
                    imtls={'PGA': [.1]}, collapse_precision=.03))
                ctx = concat(list(cm.get_ctxs(self.src, sitec)))
            out.append(ctx[numpy.lexsort((ctx.rup_id, ctx.sids))])
        for par in ['sids', 'rup_id', 'rrup', 'rjb', 'rx', 'ry0']:
            numpy.testing.assert_array_equal(out[0][par], out[1][par])

    def test_rjb_distance(self):
        rjb = self.rup.surface.get_joyner_boore_distance(self.sitec.mesh)
        self.assertAlmostEqual(rjb, self.ctx.rjb, delta=1e-3)

    def test_rrup_distance(self):
        rrup = self.rup.surface.get_min_distance(self.sitec.mesh)
        self.assertAlmostEqual(rrup, self.ctx.rrup, delta=1e-3)

    def test_rx_distance(self):
        rx = self.rup.surface.get_rx_distance(self.sitec.mesh)
        self.assertAlmostEqual(rx, self.ctx.rx, delta=1e-3)

    def test_ry0_distance(self):
        dst = self.rup.surface.get_ry0_distance(self.sitec.mesh)
        self.assertAlmostEqual(dst, self.ctx.ry0, delta=1e-3)


class GetCtxs02TestCase(unittest.TestCase):
    """
    Test for calculation of distances with caching
    """
    def setUp(self):
        # Set paths
        path = './data/context02/ruptures_0.xml'
        rup_path = os.path.join(BASE_PATH, path)
        path = './data/context02/ruptures_0_sections.xml'
        geom_path = os.path.join(BASE_PATH, path)

        # Create source
        sc = SourceConverter(investigation_time=1, rupture_mesh_spacing=2.5)
        ssm = to_python(rup_path, sc)
        geom = to_python(geom_path, sc)
        self.src = ssm[0][0]
        save_and_split([self.src], geom.sections, gettemp(suffix='.hdf5'))
        set_msparams(self.src, geom.sections)

        # Create site-collection
        site = Site(Point(0.05, 0.2), vs30=760, z1pt0=30, z2pt5=0.5,
                    vs30measured=True)
        self.sitec = SiteCollection([site])

        # Create the context maker
        gmm = AbrahamsonEtAl2014()
        param = dict(imtls={'PGA': []})
        cm = ContextMaker('*', [gmm], param)

        # extract magnitude 7 context
        [ctx] = cm.get_ctxs(self.src, self.sitec)
        self.ctx = ctx[ctx.mag == 7.0]

        # extract magnitude 7 rupture
        [self.rup] = [rup for rup in self.src.iter_ruptures() if rup.mag == 7.]

    def test_rjb_distance(self):
        rjb = self.rup.surface.get_joyner_boore_distance(self.sitec.mesh)
        self.assertAlmostEqual(rjb, self.ctx.rjb, delta=1e-3)

    def test_rrup_distance(self):
        rrup = self.rup.surface.get_min_distance(self.sitec.mesh)
        self.assertAlmostEqual(rrup, self.ctx.rrup, delta=1e-3)

    def test_rx_distance(self):
        rx = self.rup.surface.get_rx_distance(self.sitec.mesh)
        self.assertAlmostEqual(rx, self.ctx.rx, delta=1e-3)

    def test_ry0_distance(self):
        dst = self.rup.surface.get_ry0_distance(self.sitec.mesh)
        self.assertAlmostEqual(dst, self.ctx.ry0, delta=1e-3)


class FastRatesTestCase(unittest.TestCase):
    """
    Optimized ways to compute the rates for a source
    """
    @classmethod
    def setUpClass(cls):
        job_ini = os.path.join(os.path.dirname(__file__), 'data/area/job.ini')
        oq = readinput.get_oqparam(job_ini)
        csm = readinput.get_composite_source_model(oq)
        # the uncertainties are applied in the workers, one set of
        # realizations at a time, so the groups below are the sets of
        # realizations with the same uncertainties, as in classical
        [cls.grp] = csm.src_groups
        bset_values = get_bset_values(csm.full_lt, cls.grp)
        cls.src_groups = [sg for _trt, sg
                          in modified_groups(cls.grp, bset_values)]
        cls.sources = [sg[0] for sg in cls.src_groups]
        cls.cmakers = get_cmakers([sg[0].trt_smrs for sg in cls.src_groups],
                                  csm.full_lt, oq)
        cls.sitecol = readinput.get_site_collection(oq)
        with Monitor('get_rmap', measuremem=True) as cls.mon:
            cls.rmap = cls.cmakers.get_rmap(cls.src_groups, cls.sitecol)

    def test_get_rmaps(self):
        # changing 100 times abGR on an area sources is 10x faster
        # and allocates 10x less memory with get_rmaps
        with Monitor('get_rmaps', measuremem=True) as mon:
            rmaps = self.cmakers.get_rmaps(self.sources, self.sitecol)
        print(self.mon)
        print(mon)
        aac(self.rmap.array[:, :, 0], rmaps[0].array[:, :, 0])
        aac(self.rmap.array[:, :, 99], rmaps[99].array[:, :, 0])


class PlanarDistancesTestCase(unittest.TestCase):
    """
    Test for calculation of planar distances
    """
    def test(self):
        trt = TRT.ACTIVE_SHALLOW_CRUST
        rms = 2.5
        msr = WC1994()
        rar = 1.0
        tom = PoissonTOM(1.)
        usd = 0.0
        lsd = 20.0
        loc = Point(0.0, 0.0)
        mfd = ArbitraryMFD([7.0], [1.])
        npd = PMF([(1.0, NodalPlane(90., 90., 90.))])
        hdd = PMF([(1.0, 10.)])
        imtls = DictArray({'PGA': [0.01]})
        gsims = [valid.gsim('GulerceEtAl2017'),
                 valid.gsim('Atkinson2015'),
                 valid.gsim('YuEtAl2013Ms')]
        src = PointSource(
            "ps", "pointsource", trt, mfd, rms, msr, rar, tom,
            usd, lsd, loc, npd, hdd)

        sites = SiteCollection([Site(Point(0.25, 0.0, 0.0)),
                                Site(Point(0.35, 0.0, 0.0))])
        cmaker = ContextMaker(
            trt, gsims, dict(imtls=imtls, truncation_level=3.))
        cmaker.tom = tom
        [ctx] = cmaker.get_ctxs(src, sites)
        aac(ctx.rrup, [9.32409196, 20.44343079])
        aac(ctx.rx, [0., 0.])
        aac(ctx.ry0, [9.26597563, 20.38546829])
        aac(ctx.rjb, [9.26597481, 20.3854596])
        aac(ctx.rhypo, [29.54267222, 40.18243627])
        aac(ctx.rjb, [9.26597481, 20.3854596])
        aac(ctx.repi, [27.79873166, 38.91822433])
        aac(ctx.azimuth, [0., 0.])

        magd = [(r, mag) for mag, r in src.get_annual_occurrence_rates()]
        planin = src.get_planin(magd, npd.data)
        planar = build_planar(planin, numpy.array(hdd.data),
                              loc.x, loc.y, usd, lsd, rar)[0, 0]
        for par in ('rx', 'ry0', 'rjb', 'rhypo', 'repi'):
            dist = get_distances_planar(planar, sites, par)[0]
            aac(dist, ctx[par], err_msg=par)

    def test_from_planar(self):
        s = site.Site(Point(0, 0), vs30=760,
                      vs30measured=False, z1pt0=20, z2pt5=30)
        msr = WC1994()
        mag = 5.0
        aratio = 1.
        strike = 0.
        dip = 90.
        rake = 45
        trt = TRT.ACTIVE_SHALLOW_CRUST
        rup = get_planar(s, msr, mag, aratio, strike, dip, rake, trt)
        gsims = [AbrahamsonEtAl2014()]
        cm = ContextMaker(trt, gsims, dict(imtls={'PGA': []}))
        ctx = cm.from_planar(rup, hdist=100, step=5)
        mea, sig, tau, phi = cm.get_mean_stds([ctx])
        # in this example sig, tau, phi are constant on all sites
        aac(sig, .79162428)
        aac(tau, .47)
        aac(phi, .637)

        # test att_curves which are functions N-distances -> (G, M, N) arrays
        mea, sig, tau, phi = cm.get_att_curves(s, msr, mag)
        aac(mea([100., 200.]), [[[-6.21035514, -7.8108702]]])  # shp (1, 1, 2)

    def test_minimum_distance_preserves_signed_rx_point_source(self):
        # Dipping point-source rupture: sites well west of the surface
        # trace sit on the footwall (rx < 0). minimum_distance must not
        # flip them to the hanging-wall side.
        trt = TRT.ACTIVE_SHALLOW_CRUST
        tom = PoissonTOM(1.)
        # strike=0 (N-S trace), dip=45 east, rake=90 reverse
        src = PointSource(
            "ps", "pointsource", trt, ArbitraryMFD([6.0], [1.]),
            2.5, WC1994(), 1.0, tom, 0.0, 20.0, Point(0.0, 0.0),
            PMF([(1.0, NodalPlane(0., 45., 90.))]), PMF([(1.0, 7.5)]))
        sites = SiteCollection([
            Site(Point(lon, 0.0, 0.0), vs30=760, vs30measured=True,
                 z1pt0=20, z2pt5=30)
            for lon in (-0.2, -0.15, -0.1)])
        cmaker = contexts.simple_cmaker(
            [valid.gsim('ChiouYoungs2008')], ['PGA'],
            minimum_distance=5.)
        cmaker.tom = tom
        [ctx] = cmaker.get_ctxs(src, sites)
        # All three footwall sites keep rx < 0 rather than being
        # clipped to +minimum_distance.
        self.assertTrue(numpy.all(ctx.rx < 0))
        # Scalar distance magnitudes still get floored.
        self.assertTrue(numpy.all(ctx.rrup >= 5.))

    def test_clon_clat_planar(self):
        # point-source ctx has clon/clat filled when the GSIM asks for them,
        # otherwise the planar path would crash looking for a get_clon function
        trt = TRT.SUBDUCTION_INTRASLAB
        tom = PoissonTOM(1.)
        src = PointSource(
            "ps", "pointsource", trt, ArbitraryMFD([7.0], [1.]),
            2.5, WC1994(), 1.0, tom, 0.0, 100.0, Point(0.0, 0.0),
            PMF([(1.0, NodalPlane(90., 90., 90.))]), PMF([(1.0, 50.)]))
        sites = SiteCollection([
            Site(Point(0.1 * i, 0.0, 0.0), vs30=760, vs30measured=True,
                 z1pt0=20, z2pt5=30) for i in range(1, 4)])
        cmaker = contexts.simple_cmaker(
            [valid.gsim('ZhaoEtAl2016SSlabPErg')], ['PGA'])
        cmaker.tom = tom
        [ctx] = cmaker.get_ctxs(src, sites)
        aac(ctx.clat, 0., atol=1e-6)  # sites and source on the equator
        self.assertTrue(numpy.all(numpy.isfinite(ctx.clon)))


class EstimateNctxsTestCase(unittest.TestCase):
    def setUp(self):
        self.src = PointSource(
            'ps', 'pointsource', '*',
            ArbitraryMFD([4., 5., 6., 7.], [.1] * 4), 1., PointMSR(), 1.,
            tom, 0., 20., Point(0., 0.),
            PMF([(1., NodalPlane(0., 90., 0.))]),
            PMF([(.5, 5.), (.5, 10.)]))
        self.cmaker = contexts.simple_cmaker(
            [valid.gsim('ToroEtAl2002')], ['PGA'],
            maximum_distance={'default': [(5., 25.), (6., 25.)]},
            pointsource_distance={'default': 10.})
        self.sites = SiteCollection([Site(Point(0., 0., dep))
                                     for dep in [0., 10., 20., 30.]])

    def test_count_psdist(self):
        self.cmaker.max_sites_disagg = 0
        sf = SimpleNamespace(sitecol=self.sites, multiplier=2)
        counts = count_psdist([self.src], sf, self.cmaker)
        self.assertEqual(counts, {'psdist_ctxs': 20, 'exact_ctxs': 24})

    def test_close_and_far(self):
        # Two magnitudes survive. Each has two close sites (including the
        # pointsource-distance boundary), one far site and one outside.
        for max_sites, expected in [(0, 10), (10, 12)]:
            self.cmaker.max_sites_disagg = max_sites
            self.assertEqual(estimate_nctxs(
                self.cmaker, [self.src], self.sites), expected)
            self.assertEqual(estimate_nctxs(
                self.cmaker, [self.src] * 2, self.sites), expected * 2)
        self.assertEqual(estimate_nctxs(
            self.cmaker, [], self.sites), 0)

    def test_filtered_sites(self):
        # The complete collection determines fewsites, even when the
        # filtered collection is below the threshold.
        self.cmaker.max_sites_disagg = 2
        sites = self.sites.filtered([1, 2])
        self.assertEqual(estimate_nctxs(
            self.cmaker, [self.src], sites), 6)

    def test_magnitude_distance_boundary(self):
        # A site exactly at maximum_distance is counted by the estimate,
        # although it generates no contexts: the estimate is approximate.
        sites = SiteCollection.from_points([0.], [0.], [25.])
        for max_sites in [0, 10]:
            for psdist in [25., 30.]:
                self.cmaker.max_sites_disagg = max_sites
                self.cmaker.pointsource_distance = psdist
                self.assertEqual(estimate_nctxs(
                    self.cmaker, [self.src], sites), 4)


def _track_groups():
    # Record shared computations while running the original implementation.
    return mock.patch.object(
        computer.GsimComputer, '_compute_group', autospec=True,
        side_effect=computer.GsimComputer._compute_group)


class SharedGSIMTestCase(unittest.TestCase):
    def test_europe_backbones(self):
        fname = os.path.join(os.path.dirname(mosaic.__file__),
                             'EUR', 'in', 'gmmLT.xml')
        trts = ('Shallow Default', 'Craton', 'Subduction Interface',
                'Subduction Inslab', 'Non-Subduction Deep',
                'Iceland Atlantic Active Region')
        gsims_by_trt = GsimLogicTree(fname, trts).values
        for trt in trts:
            with self.subTest(trt=trt):
                cm = contexts.simple_cmaker(gsims_by_trt[trt],
                                            ['PGA', 'SA(0.5)'])
                ctx = cm.new_ctx(2)
                ctx.mag = [6.0, 7.2]
                ctx.rrup = [30.0, 110.0]
                ctx.vs30 = [300.0, 900.0]
                if 'rjb' in ctx.dtype.names:
                    ctx.rjb = ctx.rrup - 5
                if 'hypo_depth' in ctx.dtype.names:
                    ctx.hypo_depth = [18.0, 55.0]
                if 'xvf' in ctx.dtype.names:
                    ctx.xvf = [-80.0, 80.0]
                with _track_groups() as grouped:
                    actual = cm.get_mean_stds([ctx[:1], ctx[1:]])
                groups = [call.args[2] for call in grouped.call_args_list]
                sizes = [len(pairs) for pairs in groups]
                self.assertEqual(sizes.count(5), 3)
                expected = numpy.stack([
                    cm.get_4MN([ctx[:1], ctx[1:]], gsim)
                    for gsim in cm.gsims], axis=1)
                numpy.testing.assert_array_equal(actual, expected)

    def test_nshmp_preserves_weighted_poes(self):
        gsims = [
            valid.gsim(f'AbrahamsonEtAl2014NSHMP{suffix}')
            for suffix in ('Lower', 'Mean', 'Upper')]
        imtls = {'PGA': [0.1, 0.5], 'SA(0.5)': [0.1, 0.5]}
        cm = contexts.simple_cmaker(gsims, list(imtls), imtls=imtls,
                                    truncation_level=3.)
        ctx = cm.new_ctx(120)
        ctx.mag = 7.2
        ctx.rrup = numpy.linspace(7., 40., len(ctx))
        ctx.rjb = ctx.rrup - 2.
        ctx.vs30 = numpy.linspace(300., 900., len(ctx))
        ctx.dip = 60.0
        ctx.width = 15.0
        for maker in (cm, cm.copy(gsims=gsims + [gsims[1]])):
            with self.subTest(branches=len(maker.gsims)):
                separate = [maker.get_4MN([ctx], gsim)[:2] for gsim in gsims]
                # small slices, to test the splitting in several chunks
                with _track_groups() as grouped, \
                        mock.patch.object(computer, 'SLICE_ROWS', 50):
                    chunks = list(computer.gen_chunk_poes(maker, ctx))
                grouped.assert_called_once()
                self.assertGreater(len(chunks), 1)
                for poes, _mean, _sig, _tau, slc in chunks:
                    expected = numpy.stack([
                        truncnorm.get_poes(ms[:, :, slc],
                                           maker.loglevels.array, maker.phi_b)
                        for ms in separate], axis=-1)
                    expected[..., 1] = numpy.average(
                        expected, axis=-1, weights=(0.185, 0.63, 0.185))
                    # the average is computed in a single pass in float32
                    aac(poes[..., :3], expected, atol=2E-7, rtol=1E-6)
                    if len(maker.gsims) == 4:
                        numpy.testing.assert_array_equal(poes[..., 3],
                                                         poes[..., 1])

    def test_shared_kwargs_preserve_coefficient_overrides(self):
        coeffs = {'PGA': {'c0': -4.}}
        lower = CampbellBozorgnia2014(coeffs=coeffs, sigma_mu_epsilon=-1.)
        coeffs['PGA']['c0'] = -3.
        upper = CampbellBozorgnia2014(coeffs=coeffs, sigma_mu_epsilon=1.)
        cm = contexts.simple_cmaker([lower, upper], ['PGA'])
        ctx = cm.new_ctx(1)
        ctx.mag, ctx.vs30, ctx.rrup, ctx.rjb = 6.2, 350., 10., 9.
        ctx.rx, ctx.z2pt5, ctx.rake = 2., 1.2, 0.
        ctx.dip, ctx.ztor, ctx.width, ctx.hypo_depth = 60., 4., 16., 10.
        expected = numpy.stack([cm.get_4MN([ctx], gsim)
                                for gsim in cm.gsims], axis=1)
        numpy.testing.assert_array_equal(cm.get_mean_stds([ctx]), expected)

    def test_empty_region_does_not_use_default_backbone(self):
        gsims = [BooreEtAl2014(sigma_mu_epsilon=-1.),
                 BooreEtAl2014(region='', sigma_mu_epsilon=1.)]
        cm = contexts.simple_cmaker(gsims, ['SA(1.0)'])
        ctx = cm.new_ctx(2)
        ctx.mag, ctx.rjb, ctx.rake, ctx.vs30 = 6.2, 10., 0., 350.
        ctx.z1pt0 = [80., 1400.]
        expected = numpy.stack([cm.get_4MN([ctx], gsim) for gsim in gsims],
                               axis=1)
        numpy.testing.assert_array_equal(cm.get_mean_stds([ctx]), expected)

    def test_independent_median_and_sigma_scaling(self):
        options = {'gmpe': {'AkkarEtAlRjb2014': {}},
                   'set_scale_total_sigma_vector': {
                       'scaling_factor': {'PGA': 0.8}}}
        lower = ModifiableGMPE(
            **options, set_scale_median_scalar={'scaling_factor': 0.9})
        options['set_scale_total_sigma_vector']['scaling_factor']['PGA'] = 1.2
        upper = ModifiableGMPE(
            **options, set_scale_median_scalar={'scaling_factor': 1.1})
        cm = contexts.simple_cmaker([lower, upper], ['PGA'])
        ctx = cm.new_ctx(1)
        ctx.mag, ctx.vs30, ctx.rjb, ctx.rake = 6.2, 350., 9., 0.
        with mock.patch.object(lower.gmpe, 'compute',
                               wraps=lower.gmpe.compute) as backbone:
            actual = cm.get_mean_stds([ctx])
        backbone.assert_called_once()
        self.assertEqual(lower.central_key, upper.central_key)
        self.assertEqual(lower.central_key,
                         '[ModifiableGMPE.gmpe.AkkarEtAlRjb2014]')
        expected = numpy.stack([cm.get_4MN([ctx], gsim)
                                for gsim in cm.gsims], axis=1)
        numpy.testing.assert_array_equal(actual, expected)

    def test_modifiable_with_other_modifiers_runs_independently(self):
        options = {'gmpe': {'AkkarEtAlRjb2014': {}},
                   'add_delta_to_total_std_scalar': {'delta': 0.15}}
        gsims = [ModifiableGMPE(
            **options, set_scale_median_scalar={'scaling_factor': scale})
            for scale in (0.9, 1.1)]
        cm = contexts.simple_cmaker(gsims, ['PGA'])
        ctx = cm.new_ctx(1)
        ctx.mag, ctx.vs30, ctx.rjb, ctx.rake = 6.2, 350., 9., 0.
        with mock.patch.object(
                computer.GsimComputer, '_compute_group') as grouped:
            actual = cm.get_mean_stds([ctx])
        grouped.assert_not_called()
        expected = numpy.stack([cm.get_4MN([ctx], gsim) for gsim in gsims],
                               axis=1)
        numpy.testing.assert_array_equal(actual, expected)

    def test_kuehn_interpolates_once_per_imt_and_slice(self):
        gsims = [kuehn_2020.KuehnEtAl2020SInter(sigma_mu_epsilon=eps)
                 for eps in (0., -1., 1.)]
        cm = contexts.simple_cmaker(gsims, ['PGA', 'SA(0.5)'])
        ctx = cm.new_ctx(2)
        ctx.mag, ctx.rrup, ctx.vs30 = [6., 7.2], [30., 110.], [300., 900.]
        slices = [ctx[:1], ctx[1:]]
        get_adjustment = kuehn_2020.get_sigma_mu_adjustment
        with mock.patch.object(kuehn_2020, 'get_sigma_mu_adjustment',
                               wraps=get_adjustment) as interpolate:
            actual = cm.get_mean_stds(slices, split_by_mag=False)
        self.assertEqual(interpolate.call_count, len(cm.imts) * len(slices))
        expected = numpy.stack([cm.get_4MN(slices, gsim)
                                for gsim in cm.gsims], axis=1)
        numpy.testing.assert_array_equal(actual, expected)


class CollapseCtxTestCase(unittest.TestCase):
    def test(self):
        # the first two rows have the same site, rupture parameters and
        # distances within 1%, so they are merged; the others differ by
        # distance, site or rake
        ctx = numpy.rec.fromarrays(
            [[0, 0, 0, 1, 0], [6.5] * 5, [90., 90., 90., 90., 0.],
             [106., 106.2, 150., 106., 106.], [107., 107.2, 152., 107., 107.],
             [.01, .03, .01, .01, .01]],
            names='sids,mag,rake,rjb,rrup,occurrence_rate')
        out = collapse_ctx(ctx, {'mag', 'rake'}, {'rjb'}, .01)
        self.assertEqual(len(out), 4)
        [row] = out[(out.sids == 0) & (out.rake == 90.) & (out.rjb < 120)]
        numpy.testing.assert_allclose(row.occurrence_rate, .04)
        numpy.testing.assert_allclose(row.rjb, (106 * .01 + 106.2 * .03) / .04)
        numpy.testing.assert_allclose(row.rrup, (107 * .01 + 107.2 * .03) / .04)

        # nonpoissonian ruptures are not collapsed
        ctx.occurrence_rate[:] = numpy.nan
        self.assertEqual(len(collapse_ctx(ctx, {'mag'}, {'rjb'}, .01)), 5)

    def test_exact_rupture_parameters(self):
        # Small differences must survive, including for signed parameters.
        for par, value in [('mag', 6.5), ('hypo_lon', -120.), ('hypo_lat', -30.),
                           ('hypo_depth', -.1), ('ztor', 5.)]:
            with self.subTest(par=par):
                ctx = numpy.rec.fromarrays(
                    [[0] * 3, [value, value, value + .0001],
                     [106.] * 3, [.01, .03, .02]],
                    names=f'sids,{par},rrup,occurrence_rate')
                out = collapse_ctx(ctx, {par}, {'rrup'}, .01)
                self.assertEqual(len(out), 2)
                numpy.testing.assert_array_equal(
                    out[par], [value, value + .0001])
                numpy.testing.assert_allclose(out.occurrence_rate, [.04, .02])

    def test_paired_clon_clat_uses_exact_keys(self):
        # Rows 0-1 share origins (merge); row 2 differs in clon (same
        # log-distance bin, must still stay distinct under exact
        # grouping).
        ctx = numpy.rec.fromarrays(
            [[0] * 3, [6.5] * 3, [100.] * 3,
             [-70.9, -70.9, -71.1], [-33.0] * 3,
             [.01, .03, .01]],
            names='sids,mag,rrup,clon,clat,occurrence_rate')
        out = collapse_ctx(ctx, {'mag'}, {'clon_clat'}, .01)
        self.assertEqual(len(out), 2)
        [merged] = out[out.clon == -70.9]
        numpy.testing.assert_allclose(merged.occurrence_rate, .04)

    def test_individual_clon_clat_declaration_uses_exact_keys(self):
        # GSIMs like Zhao2016 declare 'clon'/'clat' individually; exact
        # grouping must keep -70.9 and -71.1 distinct at prec=.01.
        ctx = numpy.rec.fromarrays(
            [[0] * 3, [6.5] * 3, [100.] * 3,
             [-70.9, -70.9, -71.1], [-33.0] * 3,
             [.01, .03, .01]],
            names='sids,mag,rrup,clon,clat,occurrence_rate')
        out = collapse_ctx(ctx, {'mag'}, {'clon', 'clat'}, .01)
        self.assertEqual(len(out), 2)
        [merged] = out[out.clon == -70.9]
        numpy.testing.assert_allclose(merged.occurrence_rate, .04)

    def test_rounded_angles(self):
        # Group by rounded angles while retaining original context values.
        for par, value in [('dip', 30.), ('strike', 120.), ('rake', -90.)]:
            with self.subTest(par=par):
                angles = [value + .01, value + .04, value + .06]
                ctx = numpy.rec.fromarrays(
                    [[0] * 3, angles, [106.] * 3, [.01, .03, .02]],
                    names=f'sids,{par},rrup,occurrence_rate')
                out = collapse_ctx(ctx, {par}, {'rrup'}, .01)
                self.assertEqual(len(out), 2)
                numpy.testing.assert_array_equal(out[par],
                                                 [angles[0], angles[2]])
                numpy.testing.assert_allclose(out.occurrence_rate, [.04, .02])

    def test_cdep_added_to_clon_clat_grouping(self):
        # cdep is part of the clon_clat triple and of the individually
        # declared coordinate set; rows differing only in cdep stay
        # distinct under either declaration.
        ctx = numpy.rec.fromarrays(
            [[0] * 2, [6.5] * 2, [100.] * 2, [-70.9] * 2, [-33.0] * 2,
             [20.0, 25.0], [.01, .01]],
            names='sids,mag,rrup,clon,clat,cdep,occurrence_rate')
        out = collapse_ctx(ctx, {'mag'}, {'clon_clat'}, .01)
        self.assertEqual(len(out), 2)
        out = collapse_ctx(ctx, {'mag'},
                           {'clon', 'clat', 'cdep'}, .01)
        self.assertEqual(len(out), 2)

    def test_rounded_width(self):
        # The width is rounded to 0.1 km, since the widths of the ruptures
        # of a fault differ by mesh noise; NaN parameters compare equal
        widths = [10.01, 10.04, 10.06]
        ctx = numpy.rec.fromarrays(
            [[0] * 3, widths, [numpy.nan] * 3, [106.] * 3, [.01, .03, .02]],
            names='sids,width,crjb,rrup,occurrence_rate')
        out = collapse_ctx(ctx, {'width', 'crjb'}, {'rrup'}, .01)
        self.assertEqual(len(out), 2)
        numpy.testing.assert_array_equal(out.width, [widths[0], widths[2]])
        numpy.testing.assert_allclose(out.occurrence_rate, [.04, .02])


# the rows of a context array sorted, to compare arrays built in a
# different order
def _sorted_rows(ctx):
    fields = ['sids', 'mag', 'rrup', 'rjb', 'occurrence_rate']
    idx = numpy.lexsort([ctx[f] for f in reversed(fields)])
    return [ctx[f][idx] for f in fields]


class ColumnarContextTestCase(unittest.TestCase):
    def test(self):
        dt = [('mag', float), ('sids', numpy.uint32), ('rrup', float)]
        ctx = numpy.zeros(5, dt).view(numpy.recarray)
        ctx.mag = 6.
        ctx.rrup = numpy.arange(5.) * 10
        cctx = computer.ColumnarContext.new(ctx)
        self.assertIs(computer.ColumnarContext.new(cctx), cctx)
        self.assertIs(cctx.rrup, cctx['rrup'])
        self.assertTrue(cctx.rrup.flags.c_contiguous)
        aac(cctx.rrup, ctx.rrup)
        self.assertEqual(cctx.dtype, ctx.dtype)
        self.assertEqual(len(cctx), 5)

        # derived arrays are regular arrays
        far = cctx[cctx.rrup > 20]
        aac(far.rrup, [30., 40.])
        far.rrup[:] = 1.  # changed in place
        aac(far.rrup, 1.)
        aac(cctx.rrup, ctx.rrup)

        # replacing a field in a copy does not change the original
        new = copy.copy(cctx)
        new.rrup = cctx.rrup + 1
        new.repi = cctx.rrup + 2  # additional attribute
        aac(new.rrup, ctx.rrup + 1)
        aac(cctx.rrup, ctx.rrup)
        self.assertIs(computer.ColumnarContext.new(new), new)

        # replacing a field after reading it
        cctx.mag
        cctx.mag = 7.
        aac(cctx.mag, 7.)
        cctx['mag'] = 8.
        aac(cctx['mag'], 8.)
        cctx[0] = (5., 0, 1.)
        aac(cctx.mag, [5., 8., 8., 8., 8.])
        aac(cctx[['mag', 'rrup']][0].tolist(), (5., 1.))


class PsGridLevelsTestCase(unittest.TestCase):
    # 144 points at two different depths, and sites inside, near and far
    # from the grid
    def make_points(self, maxmag, npd):
        points = []
        for dep in (10., 60.):
            for lon in numpy.arange(12) * .1:
                for lat in numpy.arange(6) * .1:
                    src = PointSource(
                        str(len(points)), '', '*',
                        TruncatedGRMFD(5., maxmag, .5, 3., 1.), 2., WC1994(),
                        1.5, tom, dep - 10., dep + 10., Point(lon, lat),
                        npd, PMF([(1., dep)]))
                    src.grp_id = 0
                    points.append(src)
        return points

    def calc(self, srcs, psd, levels):
        self.sites = SiteCollection([
            Site(Point(lon, .22), vs30=760., vs30measured=False, z1pt0=50.,
                 z2pt5=1.) for lon in numpy.arange(-1., 3.5, .1)])
        cmaker = contexts.ContextMaker(
            '*', [valid.gsim('BooreAtkinson2008')],
            dict(imtls=DictArray({'PGA': numpy.logspace(-2, 0, 10)}),
                 maximum_distance=IntegrationDistance.new('1000'),
                 investigation_time=1., max_sites_disagg=1,
                 ps_grid_levels=levels,
                 pointsource_distance={'default': psd}))
        ctx = cmaker.from_srcs(srcs, self.sites)
        return cmaker.get_rmap(ctx).array[:, :, 0], ctx, cmaker

    def test(self):
        npd = PMF([(.5, NodalPlane(0., 90., 0.)),
                   (.5, NodalPlane(90., 90., 0.))])
        points = self.make_points(7.5, npd)
        exact, ctx, _ = self.calc(points, 1000., 0)
        tot = ctx.occurrence_rate.sum()
        srcs = grid_point_sources(points, 40., by_depth=True)
        for src in srcs:
            deps = {ps.location.z for ps in src.pointsources} if (
                src.code == b'p') else {src.location.z}
            self.assertEqual(len(deps), 1)
        n, err = [], []
        for levels in (0, 1, 2):
            rates, ctx, cmaker = self.calc(srcs, 80., levels)
            n.append(len(ctx))
            # all the (rupture, site) pairs are still there
            aac(ctx.occurrence_rate.sum(), tot, rtol=1E-6)
            ok = exact > 1E-4  # return periods below 10,000 years
            err.append(numpy.abs(rates[ok] / exact[ok] - 1).max())
            if levels:
                # check the estimate used to weight the sources
                est = sum(count_levels(src, self.sites, cmaker)
                          for src in srcs if src.code == b'p')
                self.assertLess(abs(est / len(ctx) - 1), .4)

        # there are less contexts and the precision is nearly the same
        self.assertLess(n[1], n[0] / 1.2)
        self.assertLess(n[2], n[1])
        self.assertLess(max(err), .13)
        self.assertLess(max(err), err[0] * 1.2)

    def test_magnitude_9(self):
        # the ruptures of the largest magnitude have a radius of hundreds of
        # km, but the levels must still be effective, see MAX_RADIUS
        vertical = PMF([(.5, NodalPlane(0., 90., 0.)),
                        (.5, NodalPlane(90., 90., 0.))])
        dipping = PMF([(.4, NodalPlane(0., 30., 90.)),
                       (.3, NodalPlane(90., 60., 90.)),
                       (.3, NodalPlane(45., 90., 0.))])
        for npd in (vertical, dipping):
            points = self.make_points(9., npd)
            radii = points[0]._get_rupture_projection_radii()
            self.assertGreater(radii[-1], 500)
            exact, ctx, _ = self.calc(points, 1000., 0)
            tot = ctx.occurrence_rate.sum()
            srcs = grid_point_sources(points, 40., by_depth=True)
            ok = exact > 1E-4
            n, err = [], []
            for levels in (0, 2):
                rates, ctx, _ = self.calc(srcs, 50., levels)
                aac(ctx.occurrence_rate.sum(), tot, rtol=1E-6)
                n.append(len(ctx))
                err.append(numpy.abs(rates[ok] / exact[ok] - 1).max())
            self.assertLess(n[1], n[0] * .75)
            # NB: averaging the strikes of the large ruptures would give
            # an error of 100% with the vertical planes
            self.assertLess(err[1], err[0])

            # without the limit all the sites are close and the
            # approximation is useless
            with mock.patch.object(contexts.point, 'MAX_RADIUS', 1E9):
                _, nolimit, _ = self.calc(srcs, 50., 2)
            self.assertGreater(len(nolimit), n[0])


class FromSrcsPsdistsTestCase(unittest.TestCase):
    def test_cell_straddling_maximum_distance(self):
        # The centroid is about 28 km from the site, but the first point
        # is only 17 km away. Only its rupture is within the 25 km cutoff.
        points = [PointSource(
            str(i), 'pointsource', '*', ArbitraryMFD([5.], [.1]),
            1., PointMSR(), 1., tom, 0., 20., Point(lon, lat),
            PMF([(1., NodalPlane(0., 90., 0.))]), PMF([(1., 5.)]))
            for i, (lon, lat) in enumerate([(0., 0.), (.2, .01)])]
        for point in points:
            point.grp_id = 0
        [src] = grid_point_sources(points, 45.)
        sites = SiteCollection([Site(Point(-.15, 0.))])
        cmaker = contexts.simple_cmaker(
            [valid.gsim('ToroEtAl2002')], ['PGA'],
            maximum_distance={'default': [(4., 25.), (6., 25.)]})
        expected = cmaker.from_srcs(points, sites)
        actual = cmaker.from_srcs([src], sites)
        self.assertEqual(len(expected), 1)
        self.assertEqual(len(actual), 1)
        aac(actual.rrup, expected.rrup)
        aac(actual.occurrence_rate, expected.occurrence_rate)

    def test_batch_magnitudes(self):
        # Batching must preserve magnitude-dependent filtering and the
        # original context rows, including the few-sites rupture IDs.
        src = PointSource(
            'ps', 'pointsource', '*',
            ArbitraryMFD([4., 5., 6., 7.], [.1] * 4), 1., WC1994(), 1.5,
            tom, 0., 20., Point(0., 0.),
            PMF([(1., NodalPlane(0., 45., 90.))]), PMF([(1., 5.)]))
        sites = SiteCollection([Site(Point(lon, 0.))
                                for lon in [0., .1, .4, 1.]])
        cmaker = contexts.simple_cmaker(
            [valid.gsim('ToroEtAl2002')], ['PGA'],
            maximum_distance={'default': [(5., 25.), (6., 100.)]})
        for max_sites in [0, 10]:
            cmaker.max_sites_disagg = max_sites
            expected = cmaker.from_srcs([src], sites, [15., 100.])
            batched = cmaker.copy(batch_point_sources=True)
            actual = batched.from_srcs([src], sites, [15., 100.])
            for psd in expected:
                numpy.testing.assert_array_equal(actual[psd], expected[psd])

    def test(self):
        # the contexts built at once for several pointsource distances
        # must be the same as the contexts built for each distance
        src = AreaSource(
            'area', 'area', '*', TruncatedGRMFD(5., 7.5, .25, 3., 1.), 2.,
            WC1994(), 1.5, PoissonTOM(1.), 0., 20.,
            PMF([(.5, NodalPlane(0., 90., 0.)),
                 (.5, NodalPlane(90., 45., 90.))]),
            PMF([(.5, 5.), (.5, 10.)]),
            Polygon([Point(0., 0.), Point(0., 1.), Point(1., 1.),
                     Point(1., 0.)]), 10.)
        srcs = grid_point_sources(list(split_source(src)), 25.)
        self.assertTrue(any(s.code == b'p' for s in srcs))  # collapsed
        sites = SiteCollection([Site(Point(lon, lat))
                                for lon in numpy.linspace(-1., 2., 7)
                                for lat in numpy.linspace(-1., 2., 7)])
        cmaker = contexts.simple_cmaker(
            [valid.gsim('ToroEtAl2002')], ['PGA'],
            maximum_distance={'default': [(5., 200.), (8., 200.)]})
        psds = [15., 25., 50., 100.]
        ctxs = cmaker.from_srcs(srcs, sites, psds)
        nctxs = [len(ctxs[psd]) for psd in psds]
        self.assertEqual(nctxs, sorted(set(nctxs)))  # strictly growing
        for psd in psds:
            exp = cmaker.copy(pointsource_distance=psd).from_srcs(srcs, sites)
            for got, ex in zip(_sorted_rows(ctxs[psd]), _sorted_rows(exp)):
                numpy.testing.assert_array_equal(got, ex)
