# -*- coding: utf-8 -*-
#
# Copyright (C) 2026 GEM Foundation
#
# OpenQuake is free software: you can redistribute it and/or modify it
# under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
import os
import pickle
import shutil
import tempfile
import unittest
from unittest import mock

import numpy

from openquake.baselib import parallel, workerpool, zeromq


class Evil(object):
    # unpickling an Evil object creates the directory path
    def __init__(self, path):
        self.path = path

    def __reduce__(self):
        return (os.makedirs, (self.path,))


def count(arr):
    return {'n': len(arr)}


class SocketTestCase(unittest.TestCase):
    def test_pickle_is_not_loaded(self):
        # A non-JSON pickle sent over the socket must not execute on receipt.
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        marker = os.path.join(tmp, 'marker')
        pull_end = 'tcp://127.0.0.1:20000-29999'
        with zeromq.Socket(pull_end, zeromq.zmq.PULL, 'bind',
                           timeout=10) as pull:
            push = zeromq.context.socket(zeromq.zmq.PUSH)
            self.addCleanup(push.close, 0)
            push.connect('tcp://127.0.0.1:%d' % pull.port)
            push.send(pickle.dumps(Evil(marker)))
            push.send_json('valid JSON')
            self.assertEqual(next(iter(pull)), 'valid JSON')
        self.assertFalse(os.path.exists(marker))


class ReadPikTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.objdir = os.path.join(self.tmp, 'objdir')
        self.other = os.path.join(self.tmp, 'other')
        os.makedirs(self.objdir)
        os.makedirs(self.other)

    def test_roundtrip_removes_the_file(self):
        path = parallel.write_pik(self.objdir, {'a': 1})
        self.assertEqual(parallel.read_pik(self.objdir, path), {'a': 1})
        self.assertFalse(os.path.exists(path))

    def test_outside_is_rejected(self):
        # A result path must resolve to a file directly inside this objdir.
        path = parallel.write_pik(self.other, 1)
        link = os.path.join(self.objdir, 'link.pik')
        os.symlink(path, link)
        traversal = os.path.join(self.objdir, os.pardir, 'other',
                                 os.path.basename(path))
        for bad in [path, link, traversal, 42, None]:
            with self.assertRaises(ValueError, msg=str(bad)):
                parallel.read_pik(self.objdir, bad)
        self.assertTrue(os.path.exists(path))  # nothing was removed


class ReadTaskTestCase(unittest.TestCase):
    def setUp(self):
        self.datadir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.datadir)
        patch = mock.patch.dict(os.environ, {'OQ_DATADIR': self.datadir})
        patch.start()
        self.addCleanup(patch.stop)
        fname = os.path.join(self.datadir, 'calc_7.hdf5')
        self.objdir = parallel.new_objdir(fname, 'preclassical')

    def test_accepted_and_removed(self):
        path = parallel.write_pik(self.objdir, ['task'])
        self.assertEqual(workerpool._read_task(path), ['task'])
        self.assertFalse(os.path.exists(path))

    def test_rejected(self):
        # a valid pickle outside the layout <datadir>/calc_*/<dir>/<file>
        outside = os.path.join(self.datadir, 'upload', 'x_1', 'a.pik')
        os.makedirs(os.path.dirname(outside))
        for path in [outside,
                     os.path.join(self.datadir, 'calc_7', 'a.pik'),
                     os.path.join(self.datadir, 'calc_7', 'x', 'a.hdf5'),
                     os.path.join(self.objdir, os.pardir, os.pardir,
                                  'etc', 'passwd'),
                     'relative/calc_7/x_1/a.pik', 42, None]:
            with self.assertRaises(ValueError, msg=str(path)):
                workerpool._read_task(path)
        with open(outside, 'wb') as f:
            pickle.dump(['task'], f)
        with self.assertRaises(ValueError):
            workerpool._read_task(outside)
        self.assertTrue(os.path.exists(outside))  # not removed


class ThrowawayTestCase(unittest.TestCase):
    def test_no_leftovers(self):
        datadir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, datadir)
        with mock.patch.dict(os.environ, {'OQ_DATADIR': datadir}):
            smap = parallel.Starmap(count, [(numpy.arange(3),)],
                                    distribute='no')
            self.assertEqual(smap.reduce(), {'n': 3})
        self.assertEqual(os.listdir(datadir), [])
