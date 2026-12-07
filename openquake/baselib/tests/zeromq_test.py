# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2017-2026 GEM Foundation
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
import pickle
import shutil
import sys
import tempfile
import threading
import unittest
from unittest import mock

from openquake.baselib import zeromq as z

KEY = b'k' * 32

# the zmq keys are used only in zmq and slurm mode, on Linux servers
NO_KEYS = sys.platform != 'linux'

# recorded by the payload of a forged message, if it is ever unpickled
RECORDED = []


def _record(what):
    RECORDED.append(what)


class _Evil:
    # the unpickling of this object calls _record
    def __reduce__(self):
        return _record, ('evil',)


def _echo_once(rep):
    # answer the first valid message with the same object
    for msg in rep:
        rep.send(msg)
        break


class ZmqTestCase(unittest.TestCase):

    @unittest.skipIf(NO_KEYS, 'no zmq key in non-cluster mode')
    def test_zmq_key(self):
        datadir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, datadir)
        fname = os.path.join(datadir, 'zmq.key')
        with mock.patch.dict(os.environ, OQ_DATADIR=datadir), \
                mock.patch.dict(z.config.webapi, authkey=''), \
                mock.patch.dict(z._KEYS, clear=True):
            key = z.zmq_key()  # creates the key file
            self.assertEqual(len(key), 32)
            self.assertEqual(os.stat(fname).st_mode & 0o777, 0o600)
            z._KEYS.clear()
            self.assertEqual(z.zmq_key(), key)  # read from the file
            self.assertEqual(os.listdir(datadir), ['zmq.key'])

    def test_zmq_key_from_authkey(self):
        # in server installations the key is derived from the authkey,
        # so that the processes of all the users share it
        with mock.patch.dict(z.config.webapi, authkey='secret'), \
                mock.patch.object(z, '_read_key') as read:
            key = z.zmq_key()
            self.assertEqual(len(key), 32)
            self.assertNotIn(b'secret', key)
            self.assertEqual(key, z.zmq_key())
        read.assert_not_called()
        # the public default key is ignored: the key file is used
        datadir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, datadir)
        with mock.patch.dict(os.environ, OQ_DATADIR=datadir), \
                mock.patch.dict(z.config.webapi, authkey=z.PUBLIC_KEY), \
                mock.patch.dict(z._KEYS, clear=True):
            self.assertNotEqual(z.zmq_key(), key)
        self.assertEqual(os.listdir(datadir), ['zmq.key'])

    @unittest.skipIf(NO_KEYS, 'no zmq key in non-cluster mode')
    def test_zmq_key_rejected(self):
        # a key readable by others, a symlink or a wrong size are refused
        datadir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, datadir)
        fname = os.path.join(datadir, 'zmq.key')
        other = os.path.join(datadir, 'other')
        with open(other, 'wb') as f:
            f.write(KEY)
        os.chmod(other, 0o600)
        os.symlink(other, fname)
        self.assertRaises(PermissionError, z._read_key, fname)
        os.remove(fname)
        with open(fname, 'wb') as f:
            f.write(KEY)
        os.chmod(fname, 0o640)
        self.assertRaises(PermissionError, z._read_key, fname)
        os.chmod(fname, 0o600)
        self.assertEqual(z._read_key(fname), KEY)
        with open(fname, 'wb') as f:
            f.write(b'short')
        self.assertRaises(ValueError, z._read_key, fname)

    def test_mac_detects_tampering(self):
        # a 10 MB message
        data = bytearray(10 * 2 ** 20)
        mac = z._mac(KEY, bytes(data))
        self.assertEqual(len(mac), 32)
        self.assertEqual(mac, z._mac(KEY, bytes(data)))
        self.assertNotEqual(mac, z._mac(b'x' * 32, bytes(data)))
        # one byte changed in the middle
        data[5 * 2 ** 20 + 1] = 1
        self.assertNotEqual(mac, z._mac(KEY, bytes(data)))
        # truncated message
        self.assertNotEqual(mac, z._mac(KEY, bytes(data[:-1])))
        # small and empty messages
        self.assertNotEqual(z._mac(KEY, b''), z._mac(KEY, b'a'))

    def test_is_loopback(self):
        self.assertTrue(z.is_loopback('tcp://127.0.0.1:1909'))
        self.assertTrue(z.is_loopback('tcp://127.0.0.1:1921-1930'))
        self.assertFalse(z.is_loopback('tcp://0.0.0.0:1909'))
        self.assertFalse(z.is_loopback('tcp://10.0.0.5:1909'))

    def test_unsigned_remote_endpoint(self):
        sock = z.Socket('tcp://0.0.0.0:20300-20399', z.zmq.REP, 'bind')
        with self.assertRaises(ValueError):
            sock.__enter__()

    def test_unsigned_loopback(self):
        rep = z.Socket('tcp://127.0.0.1:20000-20099', z.zmq.REP, 'bind',
                       timeout=5)
        with rep:
            req = z.Socket('tcp://127.0.0.1:%d' % rep.port,
                           z.zmq.REQ, 'connect', timeout=5)
            with req:
                thread = threading.Thread(target=_echo_once, args=(rep,))
                thread.start()
                self.assertEqual(req.send(('hi', 1)), ('hi', 1))
                thread.join()

    def test_signed_round_trip(self):
        with mock.patch.object(z, 'zmq_key', return_value=KEY):
            rep = z.Socket('tcp://127.0.0.1:20100-20199', z.zmq.REP, 'bind',
                           timeout=5, signed=True)
            with rep:
                req = z.Socket('tcp://127.0.0.1:%d' % rep.port,
                               z.zmq.REQ, 'connect', timeout=5, signed=True)
                with req:
                    thread = threading.Thread(target=_echo_once, args=(rep,))
                    thread.start()
                    self.assertEqual(req.send(('hi', 2)), ('hi', 2))
                    thread.join()

    def test_signed_push_pull(self):
        # the results of the workers travel on PUSH/PULL sockets
        with mock.patch.object(z, 'zmq_key', return_value=KEY):
            pull = z.Socket('tcp://127.0.0.1:20300-20399', z.zmq.PULL, 'bind',
                            timeout=5, signed=True)
            with pull:
                push = z.Socket('tcp://127.0.0.1:%d' % pull.port,
                                z.zmq.PUSH, 'connect', timeout=5, signed=True)
                with push:
                    # a big message, like the results of the tasks
                    big = b'x' * (12 * 2 ** 20)
                    push.send(('result', big))
                    for msg in pull:
                        break
        self.assertEqual(msg, ('result', big))

    def test_forged_message_is_rejected(self):
        with mock.patch.object(z, 'zmq_key', return_value=KEY):
            rep = z.Socket('tcp://127.0.0.1:20200-20299', z.zmq.REP, 'bind',
                           timeout=5, signed=True)
            with rep:
                url = 'tcp://127.0.0.1:%d' % rep.port
                got = []

                def serve():
                    # the server yields only the valid message
                    for msg in rep:
                        got.append(msg)
                        rep.send(msg)
                        break

                thread = threading.Thread(target=serve)
                thread.start()
                # a message without the right MAC, with an evil payload
                raw = z.context.socket(z.zmq.REQ)
                raw.setsockopt(z.zmq.RCVTIMEO, 5000)
                raw.connect(url)
                evil = pickle.dumps(_Evil(), pickle.HIGHEST_PROTOCOL)
                raw.send_multipart([b'\0' * 32, evil])
                self.assertEqual(raw.recv_multipart(), [b'', b''])
                raw.close()
                # then a valid message
                req = z.Socket(url, z.zmq.REQ, 'connect', timeout=5,
                               signed=True)
                with req:
                    self.assertEqual(req.send('valid'), 'valid')
                thread.join()
        self.assertEqual(got, ['valid'])
        self.assertEqual(RECORDED, [])
