# The Hazard Library
# Copyright (C) 2021 GEM Foundation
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
# along with this program.  If not, see <http://www.gnu.org/licenses/>.

import os
import tempfile
import unittest
import numpy
import matplotlib.pyplot as plt
from openquake.baselib import hdf5, general
from openquake.hazardlib.site import SiteCollection
from openquake.hazardlib import valid, contexts
from openquake.hazardlib.source.multi_fault import (
    MultiFaultSource, save_and_split, load)
from openquake.hazardlib.geo.surface import KiteSurface
from openquake.hazardlib.geo.surface.multi import build_secparams
from openquake.hazardlib.tests.geo.surface import kite_fault_test as kst
from openquake.hazardlib.sourcewriter import write_source_model
from openquake.hazardlib.sourceconverter import SourceGroup
from openquake.hazardlib.nrml import SourceModel

BASE_DATA_PATH = os.path.join(os.path.dirname(__file__), 'data')
aac = numpy.testing.assert_allclose
PLOTTING = False


class MultiFaultTestCase(unittest.TestCase):
    """
    Test the construction of multi-fault ruptures
    """
    def setUp(self):

        hsmpl = 4
        vsmpl = 2
        idl = False
        alg = False

        # Create the surface of each section
        path = os.path.join(BASE_DATA_PATH, 'profiles00')
        prf, _ = kst._read_profiles(path)
        sfc_a = KiteSurface.from_profiles(prf, vsmpl, hsmpl, idl, alg)

        path = os.path.join(BASE_DATA_PATH, 'profiles01')
        prf, _ = kst._read_profiles(path)
        sfc_b = KiteSurface.from_profiles(prf, vsmpl, hsmpl, idl, alg)

        path = os.path.join(BASE_DATA_PATH, 'profiles02')
        prf, _ = kst._read_profiles(path)
        sfc_c = KiteSurface.from_profiles(prf, vsmpl, hsmpl, idl, alg)

        # Sections
        sections = {0: sfc_a, 1: sfc_b, 2: sfc_c}

        # Rupture indexes
        rup_idxs = [numpy.uint16(x) for x in [[1, 2], [0], [1], [2],
                                              [0, 1], [0, 2], [0, 1, 2]]]

        # Magnitudes
        rup_mags = [5.8, 5.8, 5.8, 6.2, 6.2, 6.2, 6.5]
        rakes = [90.0, 90.0, 90.0, 90.0, 90.0, 90.0, 90.0]

        # Occurrence probabilities of occurrence
        pmfs = [[0.90, 0.10]] * 7
        self.sections = sections
        self.rup_idxs = rup_idxs
        self.pmfs = numpy.array(pmfs)
        self.mags = numpy.array(rup_mags)
        self.rakes = numpy.array(rakes)

    # NB: there are no flips in this test; see case_75 for that
    def test_ok(self):
        # test instantiation
        src = MultiFaultSource("01", "test", "Moon Crust",
                               self.rup_idxs, self.pmfs, self.mags, self.rakes)
        src.mutex_weight = 1.

        # test conversion into XML
        src.sections = self.sections.values()
        smodel = SourceModel([SourceGroup("Moon Crust", [src], "test_group",
                                          src_interdep='mutex')])
        fd, tmp = tempfile.mkstemp(suffix='.xml')
        with os.fdopen(fd, 'wb'):
            _sm_xml, gm_hdf5, _gm_xml = write_source_model(tmp, smodel)

        # test save and load
        fname = general.gettemp(suffix='.hdf5')
        save_and_split([src], self.sections, fname)
        [got] = load(fname)
        for name in 'mags rakes probs_occur'.split():
            numpy.testing.assert_almost_equal(
                getattr(src, name), getattr(got, name))
        for a, b in zip(src.rupture_idxs, got.rupture_idxs):
            numpy.testing.assert_almost_equal(a, b)

        # check the stored section indices
        with hdf5.File(gm_hdf5, 'r') as f:
            lines = general.decode(f['01/rupture_idxs'][:])
        self.assertEqual(lines, ['1 2', '0', '1', '2', '0 1', '0 2', '0 1 2'])

        # test rupture generation
        secparams = build_secparams(src.get_sections())
        src.set_msparams(secparams, ry0=True)
        rups = list(src.iter_ruptures())
        self.assertEqual(7, len(rups))

        # compute distances for the 7 underlying ruptures
        sitecol = SiteCollection.from_points([10.], [45.])
        sitecol._set('vs30', 760.)
        sitecol._set('vs30measured', 1)
        sitecol._set('z1pt0', 100.)
        sitecol._set('z2pt5', 5.)
        gsim = valid.gsim('AbrahamsonEtAl2014NSHMPMean')
        cmaker = contexts.simple_cmaker([gsim], ['PGA'])
        ctx = cmaker.from_srcs([src], sitecol)
        assert len(ctx) == src.num_ruptures

        if PLOTTING:
            # plotting the 3 sections and then the multisurface
            # corresponding to the first rupture, with idxs=[1, 2];
            # the closest point to the site has longitude 10.35
            for sec in src.get_sections():
                lons = sec.mesh.lons
                lats = sec.mesh.lats
                plt.scatter(lons, lats, alpha=.1)
            plt.scatter(sitecol.lons, sitecol.lats, marker='+')
            mesh0 = rups[0].surface.mesh
            plt.scatter(mesh0.lons, mesh0.lats, marker='.')
            plt.scatter(ctx.clon[0], ctx.clat[0], marker='o')
            plt.show()

        # compare with the expected distances
        tol = 1e-4
        aac(ctx.rrup, [27.51933, 0., 27.51933, 55.03832,  0., 0., 0.],
            atol=tol)
        aac(ctx.rjb, [27.51907, 0., 27.51907, 55.03687,  0., 0., 0.], atol=tol)
        aac(ctx.rx, [1.65508553e-01, 0.00000000e+00, 1.10377736e-01,
                     3.39619726e-01, 1.68873139e-05, 1.64545218e-05,
                     3.33385033e-05], atol=tol)
        aac(ctx.ry0, [2.75184898e+01, 0.00000000e+00, 2.75188866e+01,
                      5.50363388e+01, 0.00000000e+00, 7.62939453e-06,
                      1.52587891e-05], atol=tol)
        aac(ctx.clon, [10.35, 10., 10.35, 10.7, 10., 10., 10.])
        aac(ctx.clat, 45.)

    def test_clon_clat_cached_for_many_sites(self):
        # A GMM requiring clon_clat on a sitecol above max_sites_disagg
        # must still have ctx.clon / clat / cdep populated: SectionCache
        # caches clon_clat regardless of fewsites.
        src = MultiFaultSource("01", "test", "Subduction IntraSlab",
                               self.rup_idxs, self.pmfs, self.mags,
                               self.rakes)
        src.sections = self.sections.values()
        fname = general.gettemp(suffix='.hdf5')
        save_and_split([src], self.sections, fname)
        [src] = load(fname)
        src.set_msparams(build_secparams(src.get_sections()), ry0=True)
        # 11 sites > default max_sites_disagg of 10 so fewsites is False
        sitecol = SiteCollection.from_points(
            numpy.linspace(10.0, 11.0, 11),
            numpy.full(11, 45.0))
        sitecol._set('vs30', 760.)
        cmaker = contexts.simple_cmaker(
            [valid.gsim('ZhaoEtAl2016SSlabPErg')], ['PGA'])
        ctx = cmaker.from_srcs([src], sitecol)
        for attr in ('clon', 'clat', 'cdep'):
            self.assertTrue(numpy.all(numpy.isfinite(getattr(ctx, attr))))

    def test_clon_clat_per_site_argmin_selects_nearest_section(self):
        # On a multi-section rupture spanning sections 0 and 2, two
        # sites placed either side must resolve to different sections
        # via the per-site argmin over cached rrups.
        src = MultiFaultSource("01", "test", "Subduction IntraSlab",
                               self.rup_idxs, self.pmfs, self.mags,
                               self.rakes)
        src.sections = self.sections.values()
        fname = general.gettemp(suffix='.hdf5')
        save_and_split([src], self.sections, fname)
        [src] = load(fname)
        src.set_msparams(build_secparams(src.get_sections()), ry0=True)
        sitecol = SiteCollection.from_points([10.0, 10.7], [45.0, 45.0])
        sitecol._set('vs30', 760.)
        cmaker = contexts.simple_cmaker(
            [valid.gsim('ZhaoEtAl2016SSlabPErg')], ['PGA'])
        ctx = cmaker.from_srcs([src], sitecol)
        # rup_idxs index 5 is sections [0, 2]; one row per site.
        rows = ctx[ctx.rup_id == 5]
        self.assertEqual(sorted(rows.sids.tolist()), [0, 1])
        site0 = rows[rows.sids == 0][0]
        site1 = rows[rows.sids == 1][0]
        # Site 0 (west) picks section 0; site 1 (east) picks section 2.
        self.assertLess(site0.clon, site1.clon)

    def test_occur_rates(self):
        # the probabilities of zero occurrences refer to the investigation
        # time T: the annual rates are -log(P0) / T, so that the PoissonTOM
        # of the investigation time gives back P0
        T = 2.
        src = MultiFaultSource("01", "test", "Moon Crust",
                               self.rup_idxs, self.pmfs, self.mags,
                               self.rakes, investigation_time=T,
                               infer_occur_rates=True)
        aac(src.occur_rates, -numpy.log(self.pmfs[:, 0]) / T)
        aac(numpy.exp(-src.occur_rates * T), self.pmfs[:, 0])

        # with T = 1 the rates are -log(P0)
        src.investigation_time = 1.
        aac(src.occur_rates, -numpy.log(self.pmfs[:, 0]))

    def test_ko(self):
        # test invalid section IDs
        rup_idxs = [[0], [1], [3], [0], [1], [3], [0]]
        mfs = MultiFaultSource("01", "test", "Moon Crust",
                               rup_idxs, self.pmfs, self.mags, self.rakes)
        with self.assertRaises(IndexError) as ctx:
            save_and_split([mfs], self.sections, 'dummy.hdf5')
        self.assertEqual(str(ctx.exception),
                         "The section index 3 in source '01' is invalid")
