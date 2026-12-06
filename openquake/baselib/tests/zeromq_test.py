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
import pickle
import threading
import unittest
from unittest import mock

from openquake.baselib import zeromq as z

KEY = b'k' * 32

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

    def test_get_zmq_key(self):
        with mock.patch.dict(z.config.webapi, authkey=''):
            self.assertIsNone(z.get_zmq_key({}))
            # the forbidden key is treated as no key
            self.assertIsNone(z.get_zmq_key({'OQ_API_KEY': z.FORBID_KEY}))
            key = z.get_zmq_key({'OQ_API_KEY': 'secret'})
            self.assertEqual(len(key), 32)
            self.assertNotEqual(key, b'secret')
            self.assertEqual(key, z.get_zmq_key({'OQ_API_KEY': 'secret'}))
        with mock.patch.dict(z.config.webapi, authkey='from_cfg'):
            self.assertEqual(z.get_zmq_key({}),
                             z.get_zmq_key({'OQ_API_KEY': 'from_cfg'}))

    def test_mac_detects_tampering(self):
        # a message of 2.5 chunks, hashed in parallel threads
        data = bytearray(z.MAC_CHUNK * 5 // 2)
        mac = z._mac(KEY, bytes(data))
        self.assertEqual(len(mac), 32)
        self.assertEqual(mac, z._mac(KEY, bytes(data)))
        self.assertNotEqual(mac, z._mac(b'x' * 32, bytes(data)))
        # one byte changed in the second chunk
        data[z.MAC_CHUNK + 1] = 1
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

    def test_remote_endpoint_requires_key(self):
        with mock.patch.object(z, 'get_zmq_key', return_value=None):
            sock = z.Socket('tcp://0.0.0.0:20300-20399', z.zmq.REP, 'bind')
            with self.assertRaises(ValueError):
                sock.__enter__()

    def test_unsigned_loopback(self):
        with mock.patch.object(z, 'get_zmq_key', return_value=None):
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
        with mock.patch.object(z, 'get_zmq_key', return_value=KEY):
            rep = z.Socket('tcp://127.0.0.1:20100-20199', z.zmq.REP, 'bind',
                           timeout=5)
            with rep:
                req = z.Socket('tcp://127.0.0.1:%d' % rep.port,
                               z.zmq.REQ, 'connect', timeout=5)
                with req:
                    thread = threading.Thread(target=_echo_once, args=(rep,))
                    thread.start()
                    self.assertEqual(req.send(('hi', 2)), ('hi', 2))
                    thread.join()

    def test_signed_push_pull(self):
        # the results of the workers travel on PUSH/PULL sockets
        with mock.patch.object(z, 'get_zmq_key', return_value=KEY):
            pull = z.Socket('tcp://127.0.0.1:20300-20399', z.zmq.PULL, 'bind',
                            timeout=5)
            with pull:
                push = z.Socket('tcp://127.0.0.1:%d' % pull.port,
                                z.zmq.PUSH, 'connect', timeout=5)
                with push:
                    # big enough to be hashed in parallel chunks
                    big = b'x' * (3 * z.MAC_CHUNK)
                    push.send(('result', big))
                    for msg in pull:
                        break
        self.assertEqual(msg, ('result', big))

    def test_forged_message_is_rejected(self):
        with mock.patch.object(z, 'get_zmq_key', return_value=KEY):
            rep = z.Socket('tcp://127.0.0.1:20200-20299', z.zmq.REP, 'bind',
                           timeout=5)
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
                req = z.Socket(url, z.zmq.REQ, 'connect', timeout=5)
                with req:
                    self.assertEqual(req.send('valid'), 'valid')
                thread.join()
        self.assertEqual(got, ['valid'])
        self.assertEqual(RECORDED, [])
