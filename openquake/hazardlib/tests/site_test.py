# The Hazard Library
# Copyright (C) 2012-2026 GEM Foundation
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
import pickle
import unittest
import tempfile

import numpy
import pytest
from shapely import wkt

from openquake.baselib import hdf5
from openquake.hazardlib.site import (
    Site, SiteCollection, read_sids, read_sitecol)
from openquake.hazardlib.geo.point import Point
from openquake.hazardlib.geo.mesh import Mesh

assert_eq = numpy.testing.assert_equal


class SiteModelParam(object):
    def __init__(self):
        self.reference_vs30_value = 1.2
        self.reference_vs30_type = 'measured'
        self.reference_depth_to_1pt0km_per_sec = 3.4
        self.reference_depth_to_2pt5km_per_sec = 5.6


class SiteTestCase(unittest.TestCase):
    def _assert_creation(self, error=None, **kwargs):
        default_kwargs = {
            'location': Point(10, 20),
            'vs30': 10,
            'vs30measured': False,
            'z1pt0': 20,
            'z2pt5': 30,
        }
        default_kwargs.update(kwargs)
        kwargs = default_kwargs
        if error is not None:
            with self.assertRaises(ValueError) as ar:
                Site(**kwargs)
            self.assertEqual(str(ar.exception), error)
        else:
            site = Site(**kwargs)
            for attr in kwargs:
                self.assertEqual(getattr(site, attr), kwargs[attr])

    def test_wrong_vs30(self):
        error = 'vs30 must be positive'
        self._assert_creation(error=error, vs30=0)
        self._assert_creation(error=error, vs30=-1)

    def test_wrong_z1pt0(self):
        error = 'z1pt0 must be positive or set to -999'
        self._assert_creation(error=error, z1pt0=0)
        self._assert_creation(error=error, z1pt0=-1)

    def test_wrong_z2pt5(self):
        error = 'z2pt5 must be positive or set to -999'
        self._assert_creation(error=error, z2pt5=0)
        self._assert_creation(error=error, z2pt5=-1)

    def test_infer_zref(self):
        self._assert_creation(z1pt0=-999, z2pt5=-999)

    def test_successful_creation(self):
        self._assert_creation()


class SiteCollectionCreationTestCase(unittest.TestCase):
    def test_from_sites(self):
        s1 = Site(location=Point(10, 20, 30),
                  vs30=1.2, vs30measured=True,
                  z1pt0=3.4, z2pt5=5.6)
        s2 = Site(location=Point(-1.2, -3.4, -5.6),
                  vs30=55.4, vs30measured=False,
                  z1pt0=66.7, z2pt5=88.9)
        cll = SiteCollection([s1, s2])
        assert_eq(cll.vs30, [1.2, 55.4])
        assert_eq(cll.vs30measured, [True, False])
        assert_eq(cll.z1pt0, [3.4, 66.7])
        assert_eq(cll.z2pt5, [5.6, 88.9])
        assert_eq(cll.mesh.lons, [10, -1.2])
        assert_eq(cll.mesh.lats, [20, -3.4])
        assert_eq(cll.mesh.depths, [30, -5.6])
        for arr in (cll.vs30, cll.z1pt0, cll.z2pt5):
            self.assertIsInstance(arr, numpy.ndarray)
            self.assertEqual(arr.dtype, float)
        for arr in (cll.vs30measured,):
            self.assertIsInstance(arr, numpy.ndarray)
            self.assertEqual(arr.dtype, bool)
        self.assertEqual(len(cll), 2)

        # test serialization to hdf5
        fd, fpath = tempfile.mkstemp(suffix='.hdf5')
        os.close(fd)
        with hdf5.File(fpath, 'w') as f:
            f['folder'] = dict(sitecol=cll, b=[2, 3])
            newcll = f['folder/sitecol']
            self.assertEqual(newcll, cll)
            self.assertEqual(list(f['folder/b']), [2, 3])
        os.remove(fpath)

    def test_from_points(self):
        lons = [10, -1.2]
        lats = [20, -3.4]
        depths = [30, -5.6]
        req_params = 'vs30 vs30measured z1pt0 z2pt5 backarc'.split()
        cll = SiteCollection.from_points(
            lons, lats, depths, SiteModelParam(), req_params)
        assert_eq(cll.vs30, [1.2, 1.2])
        assert_eq(cll.vs30measured, [True, True])
        assert_eq(cll.z1pt0, [3.4, 3.4])
        assert_eq(cll.z2pt5, [5.6, 5.6])
        assert_eq(cll.mesh.lons, [10, -1.1999999999999886])
        assert_eq(cll.mesh.lats, [20, -3.4])
        assert_eq(cll.mesh.depths, [30, -5.6])
        assert_eq(cll.backarc, [False, False])

        for arr in (cll.vs30, cll.z1pt0, cll.z2pt5):
            self.assertIsInstance(arr, numpy.ndarray)
            self.assertEqual(arr.dtype, float)
        self.assertEqual(cll.vs30measured.dtype, numpy.bool_)
        self.assertEqual(cll.backarc.dtype, numpy.uint8)
        self.assertEqual(len(cll), 2)

        # test split_in_tiles
        tiles = cll.split_in_tiles(2)  # there are 2 sites
        self.assertEqual(len(tiles), 2)

        # test split_max
        tiles = cll.split_max(2)  # there are 2 sites, 1 tile
        self.assertEqual(len(tiles), 1)

        tiles = cll.split_max(1)  # 2 tiles of 1 site each
        self.assertEqual(len(tiles), 2)

        # test split_by_gh3
        tiles = cll.split_by_gh3()
        self.assertEqual([t.gh3 for t in tiles], [7415, 24765])

        # test geohash
        assert_eq(cll.geohash(4), numpy.array([b's5x1', b'7zrh']))

        # test duplicate points
        lons = numpy.arange(10, 20, .1)
        lons[40:50] = lons[30:40]  # add 10 duplicates
        lats = [0] * 100
        req_params = 'vs30 vs30measured z1pt0 z2pt5 backarc'.split()
        with self.assertRaises(ValueError):
            SiteCollection.from_points(
                lons, lats, None, SiteModelParam(), req_params)


class SiteCollectionFilterTestCase(unittest.TestCase):
    SITES = SiteCollection([
        Site(location=Point(10, 20, 30), vs30=1.2, vs30measured=True,
             z1pt0=3, z2pt5=5),
        Site(location=Point(11, 12, 13), vs30=55.4, vs30measured=False,
             z1pt0=6, z2pt5=8),
        Site(location=Point(0, 2, 0), vs30=2, vs30measured=True,
             z1pt0=9, z2pt5=17),
        Site(location=Point(1, 1, 3), vs30=4, vs30measured=False,
             z1pt0=22, z2pt5=11)  # 4 sites
    ])

    def test_split(self):
        # splitting in more tiles than sites
        tiles = self.SITES.split(5)
        self.assertEqual(len(tiles), 4)

    def test_filter(self):
        col = self.SITES
        filtered = col.filter(numpy.array([True, False, True, False]))
        arreq = numpy.testing.assert_array_equal
        arreq(filtered.vs30, [1.2, 2])
        arreq(filtered.vs30measured, [True, True])
        arreq(filtered.z1pt0, [3, 9])
        arreq(filtered.z2pt5, [5, 17])
        arreq(filtered.mesh.lons, [10, 0])
        arreq(filtered.mesh.lats, [20, 2])
        arreq(filtered.mesh.depths, [30, 0])
        arreq(filtered.sids, [0, 2])

        filtered = col.filter(numpy.array([False, True, True, True]))
        arreq(filtered.vs30, [55.4, 2, 4])
        arreq(filtered.vs30measured, [False, True, False])
        arreq(filtered.z1pt0, [6, 9, 22])
        arreq(filtered.z2pt5, [8, 17, 11])
        arreq(filtered.mesh.lons, [11, 0, 1])
        arreq(filtered.mesh.lats, [12, 2, 1])
        arreq(filtered.mesh.depths, [13, 0, 3])

        # test serialization to hdf5
        fd, fpath = tempfile.mkstemp(suffix='.hdf5')
        os.close(fd)
        with hdf5.File(fpath, 'w') as f:
            f['sitecol'] = filtered
            saved = f['sitecol']
            self.assertEqual(saved, filtered)
        os.remove(fpath)

    def test_filter_all_out(self):
        col = self.SITES
        filtered = col.filter(numpy.zeros(len(self.SITES), bool))
        self.assertIs(filtered, None)

    def test_reorder_and_reindex(self):
        subset = self.SITES.filtered([1, 3])
        selected = subset.select_sids([3, 0])
        assert_eq(selected.sids, [3, 0])
        assert selected.complete is self.SITES
        reordered = subset.filtered([1, 0])
        assert_eq(reordered.sids, [3, 1])
        assert_eq(reordered.lons, [1, 11])
        assert reordered.complete is self.SITES
        reindexed = reordered.reindexed()
        assert reindexed.complete is reindexed
        assert_eq(reindexed.sids, [0, 1])
        assert_eq(reordered.sids, [3, 1])

    def test_multiply_copies_all_sites(self):
        sites = SiteCollection.from_points([0, 1], [0, 0],
                                           req_site_params={'vs30'})
        sites.array['vs30'] = [-999, 760]
        updated = sites.multiply([500, 800])
        updated.check()
        assert_eq(updated.sids, [0, 1, 2, 3])
        assert_eq(updated.lons, [0, 0, 1, 1])
        assert_eq(updated.vs30, [500, 800, 500, 800])

    def test_filter_all_in(self):
        col = self.SITES
        filtered = col.filter(numpy.ones(len(self.SITES), bool))
        self.assertIs(filtered, col)

    def test_double_filter(self):
        col = self.SITES
        filtered = col.filter(numpy.array([True, False, True, True]))
        filtered2 = filtered.filter(numpy.array([False, True, False]))
        arreq = numpy.testing.assert_array_equal
        arreq(filtered2.vs30, [2])
        arreq(filtered2.vs30measured, [True])
        arreq(filtered2.z1pt0, [9])
        arreq(filtered2.z2pt5, [17])
        arreq(filtered2.mesh.lons, [0])
        arreq(filtered2.mesh.lats, [2])
        arreq(filtered2.mesh.depths, [0])
        filtered2 = filtered.filter(numpy.array([True, False, True]))
        arreq(filtered2.vs30, [1.2, 4.])

    def test_check_nan_core_params(self):
        col = SiteCollection([
            Site(location=Point(10, 20, 30), vs30=1.2, vs30measured=True,
                 z1pt0=3, z2pt5=5),
        ])
        col.add_col('z1pt4', numpy.float64, numpy.array([numpy.nan]))
        for field in ('vs30', 'z1pt0', 'z1pt4', 'z2pt5'):
            col.array[field] = numpy.nan
            with self.assertRaises(ValueError) as ar:
                col.check_nan(field)
            self.assertIn(f'Missing {field}', str(ar.exception))

    def test_within_region(self):
        region = wkt.loads('POLYGON((0 0, 9 0, 9 9, 0 9, 0 0))')
        reducedcol = self.SITES.within(region)
        # point (10, 20) is out, point (11, 12) is out, point (0, 2)
        # is on the boundary i.e. out, (1, 1) is in
        self.assertEqual(len(reducedcol), 1)

    def test_reduce(self):
        # at most nsites sites are returned, taken every n-th site in
        # geohash order with n = ceil(N / nsites)
        col = self.SITES
        self.assertEqual(len(col.reduce(1)), 1)
        self.assertEqual(len(col.reduce(2)), 2)
        self.assertEqual(len(col.reduce(3)), 2)
        self.assertEqual(len(col.reduce(4)), 4)

    def test_count_close(self):
        col = self.SITES
        location = Point(10, 20, 30)
        self.assertEqual(col.count_close(location, 0.), 1)
        self.assertEqual(col.count_close(location, 1.), 1)
        self.assertEqual(col.count_close(Point(10, 20), 1.), 0)
        record = numpy.zeros((), [('hypo', float, 3)])
        record['hypo'] = (10, 20, 30)
        self.assertEqual(col.count_close(record, 1.), 1)

    def test_count_close_mesh(self):
        col = self.SITES
        mesh = Mesh.from_coords(
            [(10, 20, 30), (0, 2, 0), (90, 0, 0)], sort=False)
        assert_eq(col.count_close(mesh, 1.), [1, 1, 0])
        assert_eq(col.count_close(mesh, 0.), [1, 1, 0])
        assert_eq(col.count_close(mesh, -1.), [0, 0, 0])
        # A filtered collection must count only its own sites.
        assert_eq(col.filtered([2]).count_close(mesh, 1.), [0, 1, 0])
        surface = Mesh(mesh.lons, mesh.lats)
        assert_eq(col.count_close(surface, 1.), [0, 1, 0])

    def test_count_close_dateline(self):
        col = SiteCollection.from_points([179.8, -179.8, 0.], [0., 0., 0.])
        mesh = Mesh.from_coords([(-179.9, 0.), (0., 0.)], sort=False)
        assert_eq(col.count_close(mesh, 50.), [2, 1])
        # Exercise a nonzero cutoff using a site directly below the query.
        col = SiteCollection.from_points([0.], [0.], [5.])
        mesh = Mesh.from_coords([(0., 0.)])
        self.assertEqual(col.count_close(Point(0., 0.), 5.), 1)
        assert_eq(col.count_close(mesh, 5.), [1])

    def test_lower_res(self):
        # collapsing together two points on the same hexagon
        small, orig_sites = self.SITES.lower_res(2)
        self.assertEqual(len(small), 3)
        numpy.testing.assert_equal(orig_sites, [[0], [1], [2, 3]])


class WithinBBoxTestCase(unittest.TestCase):
    # to understand this test case it is ESSENTIAL to plot sites and
    # bounding boxes; the code in plot_sites.py can get you started

    @classmethod
    def setUpClass(cls):
        lons = numpy.array([-180, -178, 179, 180, 180], numpy.float32)
        lats = numpy.array([-27, -28, -26, -30, -28], numpy.float32)
        cls.sites = SiteCollection.from_points(lons, lats)

    def test1(self):
        assert_eq(self.sites.within_bbox((-182, -28, -178, -26)), [0])


class SiteCollectionIterTestCase(unittest.TestCase):

    def test(self):
        s1 = Site(location=Point(10, 20),
                  vs30=1.2, vs30measured=True,
                  z1pt0=3.4, z2pt5=5.6)
        s2 = Site(location=Point(-1.2, -3.4),
                  vs30=55.4, vs30measured=False,
                  z1pt0=66.7, z2pt5=88.9)
        cll = SiteCollection([s1, s2])

        cll_sites = list(cll)
        for i, s in enumerate([s1, s2]):
            self.assertEqual(s, cll_sites[i])

    def test_depths_go_to_zero(self):
        # Depth information is zero when a :class:`Site`
        # contains only (lon, lat)
        s1 = Site(location=Point(10, 20),
                  vs30=1.2, vs30measured=True,
                  z1pt0=3.4, z2pt5=5.6)
        s2 = Site(location=Point(-1.2, -3.4),
                  vs30=55.4, vs30measured=False,
                  z1pt0=66.7, z2pt5=88.9)
        cll = SiteCollection([s1, s2])

        cll_sites = list(cll)
        exp_s1 = Site(location=Point(10, 20, 0.0),
                      vs30=1.2, vs30measured=True,
                      z1pt0=3.4, z2pt5=5.6)
        exp_s2 = Site(location=Point(-1.2, -3.4, 0.0),
                      vs30=55.4, vs30measured=False,
                      z1pt0=66.7, z2pt5=88.9)

        for i, s in enumerate([exp_s1, exp_s2]):
            self.assertEqual(s, cll_sites[i])

        # test equality of site collections
        sc = SiteCollection([exp_s1, exp_s2])
        self.assertEqual(cll, sc)


class SitePickleTestCase(unittest.TestCase):
    # Tests for pickling Sites.

    def test_dumps_and_loads(self):
        point = Point(1, 2, 3)
        site1 = Site(point, 760.0, 100.0, 5.0)
        site2 = pickle.loads(pickle.dumps(site1))
        self.assertEqual(site1, site2)


# write the columns of a site collection as done by older versions of
# the engine, i.e. without the IDs of the active sites
def _write_legacy(h5, key, sitecol):
    names = sitecol.array.dtype.names
    for name in names:
        h5[f'{key}/{name}'] = sitecol.array[name]
    h5.save_attrs(key, {'__pdcolumns__': ' '.join(names)},
                  __pyclass__=hdf5.cls2dotname(SiteCollection))


def test_store_filtered_sitecol(tmp_path):
    sites = SiteCollection.from_points([0, 1, 2, 3], [0, 0, 0, 0])
    active = sites.filtered([1, 3])
    path = str(tmp_path / 'sites.hdf5')
    with hdf5.File(path, 'w') as h5:
        h5['sitecol'] = active
    with hdf5.File(path, 'r') as h5:
        # the complete collection is stored once, with the active IDs
        assert list(h5['sitecol/lon'][()]) == [0, 1, 2, 3]
        assert list(h5['sitecol/active'][()]) == [1, 3]
        assert 'complete' not in h5
        assert list(read_sids(h5)) == [1, 3]
        sitecol = h5['sitecol']
    assert sitecol == active
    assert sitecol.complete == sites
    sitecol.check()


def test_store_complete_sitecol(tmp_path):
    sites = SiteCollection.from_points([0, 1, 2], [0, 0, 0])
    path = str(tmp_path / 'sites.hdf5')
    with hdf5.File(path, 'w') as h5:
        h5['sitecol'] = sites
    with hdf5.File(path, 'r') as h5:
        assert 'active' not in h5.getitem('sitecol')
        assert list(read_sids(h5)) == [0, 1, 2]
        sitecol = h5['sitecol']
    assert sitecol == sites
    assert sitecol.complete is sitecol


def test_read_legacy_sitecol(tmp_path):
    # older versions of the engine stored the active sites in `sitecol`
    # and the complete collection in `complete`
    sites = SiteCollection.from_points([0, 1, 2], [0, 0, 0])
    path = str(tmp_path / 'legacy.hdf5')
    with hdf5.File(path, 'w') as h5:
        _write_legacy(h5, 'sitecol', sites.filtered([0, 2]))
        _write_legacy(h5, 'complete', sites)
    with hdf5.File(path, 'r') as h5:
        sitecol = read_sitecol(h5)
    assert list(sitecol.sids) == [0, 2]
    assert sitecol.complete == sites
    sitecol.check()


def test_check_inconsistent_subset():
    sites = SiteCollection.from_points([0, 1, 2], [0, 0, 0],
                                       req_site_params={'vs30'})
    subset = sites.filtered([0, 2])
    subset.check()
    subset.array['vs30'] = 400  # changed in the subset only
    with pytest.raises(ValueError, match=r"\['vs30'\] differ"):
        subset.check()
    with pytest.raises(ValueError, match="duplicated site IDs"):
        sites.filtered([1, 1]).check()

class MultiplyTestCase(unittest.TestCase):
    def test_custom_site_id_is_unique(self):
        # the sites are multiplied by three vs30 values, and their
        # custom_site_ids differ since they end with the index of the vs30
        s1 = Site(location=Point(10, 20), vs30=760., vs30measured=True,
                  z1pt0=3.4, z2pt5=5.6)
        s2 = Site(location=Point(-1.2, -3.4), vs30=760., vs30measured=False,
                  z1pt0=66.7, z2pt5=88.9)
        sitecol = SiteCollection([s1, s2])
        sitecol.array['vs30'] = -999.  # the sites to multiply
        sitecol = sitecol.multiply([425., 365., 530.])
        csi = [c.decode('ascii') for c in sitecol.custom_site_id]
        self.assertEqual(csi, ['0:0', '0:1', '0:2', '1:0', '1:1', '1:2'])
        self.assertEqual(len(set(csi)), len(csi))

    def test_max_length_site_id(self):
        # 6 bytes plus the ':0' suffix fill the 8 bytes of custom_site_id
        s1 = Site(location=Point(10, 20), vs30=760., vs30measured=True,
                  z1pt0=3.4, z2pt5=5.6)
        sitecol = SiteCollection([s1])
        sitecol.add_col('custom_site_id', 'S8', ['ABCDEF'])
        sitecol.array['vs30'] = -999.
        sitecol = sitecol.multiply([425., 365.])
        csi = [c.decode('ascii') for c in sitecol.custom_site_id]
        self.assertEqual(csi, ['ABCDEF:0', 'ABCDEF:1'])

    def test_truncated_site_id(self):
        # 8 bytes do not leave room for the ':0' suffix, so the ID is
        # stripped of its last characters
        s1 = Site(location=Point(10, 20), vs30=760., vs30measured=True,
                  z1pt0=3.4, z2pt5=5.6)
        sitecol = SiteCollection([s1])
        sitecol.add_col('custom_site_id', 'S8', ['ABCDEFGH'])
        sitecol.array['vs30'] = -999.
        sitecol = sitecol.multiply([425., 365.])
        csi = [c.decode('ascii') for c in sitecol.custom_site_id]
        self.assertEqual(csi, ['ABCDEF:0', 'ABCDEF:1'])

    def test_truncated_site_id_collision(self):
        # the stripped IDs of the two sites are equal, which is an error
        s1 = Site(location=Point(10, 20), vs30=760., vs30measured=True,
                  z1pt0=3.4, z2pt5=5.6)
        s2 = Site(location=Point(-1.2, -3.4), vs30=760., vs30measured=False,
                  z1pt0=66.7, z2pt5=88.9)
        sitecol = SiteCollection([s1, s2])
        sitecol.add_col('custom_site_id', 'S8', ['ABCDEFGH', 'ABCDEFGI'])
        sitecol.array['vs30'] = -999.
        sitecol = sitecol.multiply([425., 365.])
        with self.assertRaises(ValueError):
            sitecol.check_custom_site_id()

    def test_single_vs30_keeps_site_id(self):
        # with a single vs30 each site has a single copy, so its ID is kept
        # even if it fills all the 8 bytes of custom_site_id
        s1 = Site(location=Point(10, 20), vs30=760., vs30measured=True,
                  z1pt0=3.4, z2pt5=5.6)
        sitecol = SiteCollection([s1])
        sitecol.add_col('custom_site_id', 'S8', ['ASCESITE'])
        sitecol.array['vs30'] = -999.
        sitecol = sitecol.multiply([760.])
        csi = [c.decode('ascii') for c in sitecol.custom_site_id]
        self.assertEqual(csi, ['ASCESITE'])


class CheckCustomSiteIdTestCase(unittest.TestCase):
    def test_duplicates(self):
        s1 = Site(location=Point(10, 20), vs30=760., vs30measured=True,
                  z1pt0=3.4, z2pt5=5.6)
        s2 = Site(location=Point(-1.2, -3.4), vs30=760., vs30measured=False,
                  z1pt0=66.7, z2pt5=88.9)
        sitecol = SiteCollection([s1, s2])
        sitecol.add_col('custom_site_id', 'S8', ['520', '520'])
        with self.assertRaises(ValueError) as ctx:
            sitecol.check_custom_site_id()
        self.assertIn('520', str(ctx.exception))
        sitecol.array['custom_site_id'] = [b'520', b'521']
        sitecol.check_custom_site_id()  # no error
