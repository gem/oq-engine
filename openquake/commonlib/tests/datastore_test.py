# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2015-2026 GEM Foundation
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

import re
import os
import unittest
import tempfile
from contextlib import closing
import numpy
import pytest
from openquake.baselib import hdf5
from openquake.commonlib import datastore, logs, readinput
from openquake.calculators.base import check_site_ids
from openquake.hazardlib.site import SiteCollection
from openquake.qa_tests_data.scenario import case_33

DATA = os.path.join(os.path.dirname(__file__), 'data')
JOB_INI = os.path.join(os.path.dirname(case_33.__file__), 'job1.ini')


def test_read_sitecol_with_parent(tmp_path):
    grid = SiteCollection.from_points([1, 2, 3], [0, 0, 0])
    subset = grid.filtered([1, 2])
    parent = datastore.DataStore(str(tmp_path / 'parent.hdf5'), mode='w')
    child = datastore.DataStore(str(tmp_path / 'child.hdf5'), mode='w')
    with closing(parent), closing(child):
        child.parent = parent
        parent['sitecol'] = subset

        # the child reads the filtered sites of the parent, with its grid
        inherited = child['sitecol']
        numpy.testing.assert_equal(inherited.array, subset.array)
        numpy.testing.assert_equal(inherited.complete.array, grid.array)

        # a child storing a subset of the parent sites keeps the grid
        child['sitecol'] = inherited.filtered([1])
        active = child['sitecol']
        numpy.testing.assert_equal(active.sids, [2])
        numpy.testing.assert_equal(active.complete.array, grid.array)

        # the stored collection can be replaced by a complete one
        new_grid = SiteCollection.from_points([8, 9], [0, 0])
        child['sitecol'] = new_grid
        active = child['sitecol']
        assert active.complete is active
        numpy.testing.assert_equal(active.array, new_grid.array)


def test_check_inherited_site_ids(tmp_path):
    grid = SiteCollection.from_points([1, 2, 3], [0, 0, 0])
    parent = datastore.DataStore(str(tmp_path / 'parent.hdf5'), mode='w')
    child = datastore.DataStore(str(tmp_path / 'child.hdf5'), mode='w')
    with closing(parent), closing(child):
        child.parent = parent
        # the site IDs of the GMFs are checked only for imported GMFs
        oq = readinput.get_oqparam(JOB_INI)
        oq.inputs['gmfs'] = ['gmfs.hdf5']
        parent['oqparam'] = oq
        parent['sitecol'] = grid
        child['sitecol'] = grid.filtered([0])
        parent['gmf_data/sid'] = numpy.array([2], dtype='u4')
        parent['station_data/site_id'] = numpy.array([2], dtype='u4')
        check_site_ids(child)
        parent.hdf5['station_data/site_id'][0] = 3
        with pytest.raises(ValueError, match='station_data/site_id'):
            check_site_ids(child)
        parent.hdf5['station_data/site_id'][0] = 2
        parent.hdf5['gmf_data/sid'][0] = 3
        with pytest.raises(ValueError, match='gmf_data/sid'):
            check_site_ids(child)


class DataStoreTestCase(unittest.TestCase):
    """
    Testing the complex interaction between datastore and database
    """
    def setUp(self):
        log = logs.init(
            "job", {'calculation_mode': 'scenario', 'sites': '0 0'})
        with log:
            self.dstore = datastore.new(log.calc_id, log.get_oqparam())

    def tearDown(self):
        self.dstore.close()
        self.dstore.clear()

    def test_hdf5(self):
        # store numpy arrays as hdf5 files
        lst = ['oqparam', 'performance_data', 'starmap_info', 'task_info',
               'task_sent']
        self.assertEqual(sorted(self.dstore), lst)
        # performance_data, task_info, task_sent
        self.dstore['/key1'] = value1 = numpy.array(['a', 'b'], dtype=bytes)
        self.dstore['/key2'] = numpy.array([1, 2])
        self.assertEqual(list(self.dstore), [
            'key1', 'key2', 'oqparam', 'performance_data',
            'starmap_info', 'task_info', 'task_sent'])
        del self.dstore['/key2']
        self.assertEqual(list(self.dstore), [
            'key1', 'oqparam', 'performance_data', 'starmap_info',
            'task_info', 'task_sent'])
        numpy.testing.assert_equal(self.dstore['key1'], value1)

        self.assertGreater(self.dstore.getsize('key1'), 0)
        self.assertGreater(self.dstore.getsize(), 0)

        # test creating and populating a dset
        dset = self.dstore.hdf5.create_dataset('dset', shape=(4, 2),
                                               dtype=int)
        dset[0] = [1, 2]
        dset[3] = [4, 5]
        numpy.testing.assert_equal(
            self.dstore['dset'][:], [[1, 2], [0, 0], [0, 0], [4, 5]])

        # it is possible to store twice the same key (work around a bug)
        self.dstore['key1'] = 'value1'

        # test `in` functionality with composite keys
        self.dstore['a/b'] = 42
        self.assertTrue('a/b' in self.dstore)

    def test_export_path(self):
        path = self.dstore.export_path('hello.txt', tempfile.mkdtemp())
        mo = re.search(r'hello_\d+', path)
        self.assertIsNotNone(mo)

    def test_store_retrieve_files(self):
        fnames = []
        for cwd, dirs, files in os.walk(os.path.dirname(__file__)):
            for f in files:
                if f.endswith('.py'):
                    fnames.append(os.path.join(cwd, f))
        self.dstore.store_files(fnames)
        for name, data in self.dstore.retrieve_files():
            print(name)
        print(self.dstore.get_file(name))

    def test_hdf5_to_npz(self):
        # test a metadata bug with h5py 2.10.0
        # https://github.com/numpy/numpy/issues/14142#issuecomment-620980980
        dt = [('id', '<S20'), ('ordinal', numpy.uint32)]
        arr0 = numpy.array([(b'a11', 1), (b'a12', 2)], dt)
        self.dstore['assets'] = arr0
        arr1 = self.dstore['assets'][()]
        arr1.dtype = [(n, str(arr1.dtype[n])) for n in arr1.dtype.names]
        fd, fname = tempfile.mkstemp(suffix='.npz')
        os.close(fd)
        numpy.savez(fname, array=arr1)
        print('Saved %s' % fname)
        arr2 = numpy.load(fname)['array']
        self.assertEqual(arr2.dtype, dt)
        os.remove(fname)

    def test_sel(self):
        # test dstore.sel
        N, M, L = 1, 2, 3
        imts = 'PGA', 'SA(1.0)'
        self.dstore['hcurves'] = numpy.zeros((N, M, L))
        self.dstore.set_shape_descr('hcurves', sid=[0], imt=imts, lvl=L)
        arr = self.dstore.sel('hcurves', imt='PGA', lvl=2)
        self.assertEqual(arr.shape, (1, 1, 1))

    def test_pandas(self):
        sids = numpy.arange(3)
        eids = [2, 2, 0]
        vals = [.1, .2, .3]
        self.dstore['df/sid'] = sids
        self.dstore['df/eid'] = eids
        self.dstore['df/val'] = vals
        self.dstore.getitem('df').attrs['__pdcolumns__'] = 'sid eid val'

        # testing slice
        df = self.dstore.read_df('df', 'sid', slc=slice(1, 3))
        print(df)

        # testing selection
        df = self.dstore.read_df('df', 'eid', sel={'eid': 2, 'sid': 0})
        self.assertEqual(list(df.index), [2])
        self.assertEqual(list(df.sid), [0])
        self.assertEqual(list(df.val), [.1])

        # testing list selection
        df = self.dstore.read_df('df', 'eid', sel={'sid': [0, 2]})
        self.assertEqual(list(df.val), [.1, .3])

    def test_pandas_vlen(self):
        self.dstore['test/val'] = [.2, .3]
        self.dstore.hdf5.save_vlen(
            'test/val_', [numpy.array([1]), numpy.array([2, 3])])
        self.dstore.getitem('test').attrs['__pdcolumns__'] = 'val val_'
        df = self.dstore.read_df('test')
        numpy.testing.assert_equal(df['val_'].loc[0], [1])
        numpy.testing.assert_equal(df['val_'].loc[1], [2, 3])

    def test_ArrayWrapper(self):
        dic = dict(shape_descr=['taxonomy', 'occupancy'],
                   taxonomy=['RC', 'WOOD'],
                   occupancy=['RES', 'IND', 'COM'])
        arr = numpy.zeros((2, 3))
        arr[0, 0] = 2000.
        arr[0, 1] = 5000.
        arr[1, 0] = 500.
        aw = hdf5.ArrayWrapper(arr, dic)
        self.dstore['aw'] = aw
        aw1 = self.dstore['aw']
        print(aw1)
        aw.save('aw2', self.dstore.hdf5)
        aw2 = self.dstore['aw2']
        print(aw2)
        print(self.dstore.getitem('aw/taxonomy'))
        print(self.dstore.getitem('aw2/taxonomy'))

    def test_import_csv(self):
        # test that a file with investigation_time=None can be imported
        fname = os.path.join(DATA, 'avg_losses.csv')
        fields = ['asset_id', 'MACRO_TAXONOMY']
        self.dstore.import_csv(fname, 'avg_losses', fields)
