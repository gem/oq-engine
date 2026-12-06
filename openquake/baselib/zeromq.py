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
"""
Here is the simplest client-server you can build with zeromq:

# client
with Socket('tcp://127.0.0.1:8000', zmq.REQ, 'connect') as sock:
    for char in 'abc':
        sock.send(char)

# server
with Socket('tcp://127.0.0.1:8000', zmq.REP, 'bind') as sock:
    for msg in sock:
        print(msg)
        sock.send('ok')  # mandatory!
"""
import os
import re
import zmq
import time
import hmac
import pickle
import hashlib
import logging
from concurrent.futures import ThreadPoolExecutor

from openquake.baselib import config

context = zmq.Context()

# Check worker status for lost results after this many seconds of silence.
STALL_WARN = 200

# from integer socket_type to string
SOCKTYPE = {zmq.REQ: 'REQ', zmq.REP: 'REP',
            zmq.PUSH: 'PUSH', zmq.PULL: 'PULL',
            zmq.ROUTER: 'ROUTER', zmq.DEALER: 'DEALER'}

# placeholder key shipped in the old openquake.cfg files: since it is
# published, it is forbidden and treated as no key
FORBID_KEY = 'changeme'

# size of the chunks of a message hashed in parallel by _mac
MAC_CHUNK = 4 * 2 ** 20
_POOL = {}  # keys 'pid' and 'pool', see _get_pool


class TimeoutError(RuntimeError):
    pass


class BadSignature(RuntimeError):
    pass


def get_zmq_key(environ=os.environ):
    """
    :returns:
        the HMAC key derived from the authkey (same precedence as the
        internal API) or None if no key is set or it is the FORBID_KEY
    """
    key = environ.get('OQ_API_KEY') or config.webapi.get('authkey') or ''
    if not key or key == FORBID_KEY:
        return None
    return hmac.digest(key.encode(), b'oq-zmq', 'sha256')


def is_loopback(end_point):
    # host part of tcp://host:port or tcp://host:min-max
    host = end_point.split('://', 1)[1].rsplit(':', 1)[0]
    return host == '127.0.0.1'


def _sha256(part):
    # SHA-256 digest of a chunk of bytes
    return hashlib.sha256(part).digest()


def _get_pool():
    # thread pool for hashing, recreated after a fork
    pid = os.getpid()
    if _POOL.get('pid') != pid:
        _POOL['pid'] = pid
        _POOL['pool'] = ThreadPoolExecutor(min(8, os.cpu_count() or 1))
    return _POOL['pool']


def _mac(key, pik):
    # HMAC-SHA256 of the length and of the SHA-256 digests of the 4 MB
    # chunks of a pickled message (32 bytes); the chunks of big messages
    # are hashed in parallel threads, since hashlib releases the GIL: a
    # plain HMAC of the whole message would halve the throughput
    view = memoryview(pik)
    parts = [view[i:i + MAC_CHUNK] for i in range(0, len(view), MAC_CHUNK)]
    if len(parts) > 1:
        digests = _get_pool().map(_sha256, parts)
    else:
        digests = map(_sha256, parts)
    head = len(view).to_bytes(8, 'little')
    return hmac.digest(key, head + b''.join(digests), 'sha256')


def bind(end_point, socket_type):
    """
    Bind to a zmq URL; raise a proper error if the URL is invalid; return
    a zmq socket.
    """
    sock = context.socket(socket_type)
    try:
        sock.bind(end_point)
    except zmq.error.ZMQError as exc:
        sock.close()
        raise exc.__class__('%s: %s' % (exc, end_point))
    return sock


def connect(end_point, socket_type):
    """
    Connect to a zmq URL; raise a proper error if the URL is invalid; return
    a zmq socket.
    """
    sock = context.socket(socket_type)
    try:
        sock.connect(end_point)
    except zmq.error.ZMQError as exc:
        sock.close()
        raise exc.__class__('%s: %s' % (exc, end_point))
    return sock


class Socket(object):
    """
    A Socket class to be used with code like the following::

     # server
     with Socket('tcp://127.0.0.1:9000', zmq.REP, 'bind') as sock:
         for tup in sock:
             sock.send(tup)

     # client
     with Socket('tcp://127.0.0.1:9000', zmq.REQ, 'connect') as sock:
        sock.send(tup)

    It also support zmq.PULL/zmq.PUSH sockets, which are asynchronous.

    :param end_point: zmq end point string
    :param socket_type: zmq socket type (integer)
    :param mode: default 'bind', accepts also 'connect'
    :param timeout: default 30s, used when polling the underlying socket
    :param starmap: associated Starmap (the regular case) or None

    If the authkey is set, the messages are signed (see get_zmq_key); a
    key is mandatory for end points which are not on 127.0.0.1.
    """
    # NB: the timeout has to be large since starting a workerpool can be
    # slow due to numba compiling everything, so you have to wait
    def __init__(self, end_point, socket_type, mode, timeout=30,
                 starmap=None):
        assert socket_type in (zmq.REP, zmq.REQ, zmq.PULL, zmq.PUSH)
        assert mode in ('bind', 'connect'), mode
        if mode == 'bind':
            assert 'localhost' not in end_point, 'Use 127.0.0.1 instead'
        self.end_point = end_point
        self.socket_type = socket_type
        self.mode = mode
        self.timeout = timeout * 1000  # milliseconds
        self.starmap = starmap
        self.running = False
        self.key = get_zmq_key()  # None means unsigned messages

    def __enter__(self):
        """Instantiate the underlying zmq socket"""
        # unsigned messages are unpickled without any check, so they
        # are accepted only on the local machine
        if self.key is None and not is_loopback(self.end_point):
            raise ValueError('Set the authkey in openquake.cfg to use %s'
                             % self.end_point)
        # first check if the end_point ends in :<min_port>-<max_port>
        port_range = re.search(r':(\d+)-(\d+)$', self.end_point)
        if port_range:
            assert self.mode == 'bind', self.mode
            p1, p2 = map(int, port_range.groups())
            end_point = self.end_point.rsplit(':', 1)[0]  # strip port range
            self.zsocket = context.socket(self.socket_type)
            while True:
                try:
                    # NB: will raise a ZMQBindError if no port is available
                    port = self.zsocket.bind_to_random_port(end_point, p1, p2)
                except zmq.error.ZMQBindError:
                    logging.info('Waiting for a zmq port')
                    time.sleep(30)
                else:
                    break
            self.port = port
        elif self.mode == 'bind':
            self.zsocket = bind(self.end_point, self.socket_type)
        else:  # connect
            self.zsocket = connect(self.end_point, self.socket_type)
        port = re.search(r':(\d+)$', self.end_point)
        if port:
            self.port = int(port.group(1))
        self.zsocket.__enter__()
        self.num_sent = 0
        return self

    def close(self):
        if hasattr(self, 'zsocket') and not self.zsocket.closed:
            self.zsocket.close()

    def __exit__(self, *args):
        self.close()

    def __del__(self):
        self.close()

    def __iter__(self):
        """
        Iterate on the socket and yield the received arguments. Exits if

        1. the flag .running is set to False
        2. SIGTERM is sent
        3. the underlying task pool is broken
        """
        # works with zmq.REP and zmq.PULL sockets
        self.running = True
        t_last = time.monotonic()  # last time a message was received
        while self.running:
            try:
                got_something = self.zsocket.poll(self.timeout)
                if got_something:
                    try:
                        res = self._recv_obj()
                    except BadSignature as exc:
                        logging.warning('Rejected a message: %s', exc)
                        if self.socket_type == zmq.REP:
                            # a REP socket must reply before receiving
                            self.zsocket.send_multipart([b'', b''])
                        continue
                    t_last = time.monotonic()
                    yield res
                else:
                    waited = time.monotonic() - t_last
                    if self.starmap is not None:
                        # processpool: possibly raise BrokenProcessPool;
                        # zmq/slurm: report which tasks are stuck (if any)
                        self.starmap.poll_timeout(self, waited)
                if self.socket_type == zmq.PULL:
                    logging.debug('Waiting on %s:%d', self, self.port)
            except zmq.ZMQError:
                # sending SIGTERM raises ZMQError
                break

    def send(self, obj):
        """
        Send an object to the remote server; block and return the reply
        if the socket type is REQ.

        :param obj:
            the Python object to send
        """
        try:
            self._send_obj(obj)
        except Exception as exc:
            # usual for objects bigger than 4 GB
            raise exc.__class__('%s: %r' % (exc, obj))
        self.num_sent += 1
        if self.socket_type == zmq.REQ:
            ok = self.zsocket.poll(self.timeout)
            if not ok:
                raise TimeoutError('While sending %r to %s' %
                                   (obj, self.end_point))
            return self._recv_obj()

    def _send_obj(self, obj):
        # unsigned: plain pickle; signed: the MAC is sent before the pickle
        if self.key is None:
            self.zsocket.send_pyobj(obj)
        else:
            pik = pickle.dumps(obj, pickle.HIGHEST_PROTOCOL)
            self.zsocket.send_multipart([_mac(self.key, pik), pik])

    def _recv_obj(self):
        # if signed, the MAC is checked before unpickling anything
        if self.key is None:
            return self.zsocket.recv_pyobj()
        # copy=False avoids copying big messages; buffer is a memoryview
        frames = self.zsocket.recv_multipart(copy=False)
        if len(frames) != 2:
            raise BadSignature('%d frames from %s' % (
                len(frames), self.end_point))
        mac, pik = frames[0].bytes, frames[1].buffer
        if not hmac.compare_digest(mac, _mac(self.key, pik)):
            raise BadSignature('wrong MAC from %s' % self.end_point)
        return pickle.loads(pik)

    def __repr__(self):
        return '<%s %s %s>' % (self.__class__.__name__,
                               SOCKTYPE[self.socket_type], self.mode)
