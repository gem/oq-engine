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
import sys
import zmq
import stat
import time
import hmac
import uuid
import pickle
import secrets
import logging

from openquake.baselib import config, get_datadir

context = zmq.Context()

# Check worker status for lost results after this many seconds of silence.
STALL_WARN = 200

# from integer socket_type to string
SOCKTYPE = {zmq.REQ: 'REQ', zmq.REP: 'REP',
            zmq.PUSH: 'PUSH', zmq.PULL: 'PULL',
            zmq.ROUTER: 'ROUTER', zmq.DEALER: 'DEALER'}

_KEYS = {}  # path of the key file -> key, see zmq_key

# default authkey of the old configuration files: since it is public, it is
# treated as no key
PUBLIC_KEY = 'changeme'


class TimeoutError(RuntimeError):
    pass


class BadSignature(RuntimeError):
    pass


def zmq_key():
    """
    :returns:
        the 32 bytes key signing the zmq messages in zmq and slurm mode:
        derived from the authkey in openquake.cfg, if set, otherwise read
        from <datadir>/zmq.key, which is created at the first call
    """
    # in a server installation (where install.py sets the authkey) the
    # workers run as the user openquake and receive the tasks of all the
    # users, so they need a key shared by all; the environment variable
    # OQ_API_KEY is not used, since the workers started via ssh do not see it
    authkey = config.webapi.get('authkey')
    if authkey and authkey != PUBLIC_KEY:
        return hmac.digest(authkey.encode(), b'oq-zmq', 'sha256')
    # otherwise the master and the workers run as the same user
    fname = os.path.join(get_datadir(), 'zmq.key')
    if fname not in _KEYS:
        if not os.path.exists(fname):
            _create_key(fname)
        _KEYS[fname] = _read_key(fname)
    return _KEYS[fname]


def _create_key(fname):
    # the key is written in a temporary file and then hard-linked, so that
    # the key file appears atomically even if several processes race
    # (also on NFS); the loser of the race simply reads the winner's key
    os.makedirs(os.path.dirname(fname), exist_ok=True)
    tmp = '%s.%s' % (fname, uuid.uuid4().hex)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'wb') as f:
        f.write(secrets.token_bytes(32))
    try:
        os.link(tmp, fname)
    except FileExistsError:
        pass
    finally:
        os.remove(tmp)


def _read_key(fname):
    # the key must be a regular file readable only by its owner, i.e.
    # the user running the master and the workerpools
    st = os.lstat(fname)
    if not stat.S_ISREG(st.st_mode):
        raise PermissionError('%s is not a regular file' % fname)
    if sys.platform != 'win32' and (
            st.st_uid != os.getuid() or st.st_mode & 0o077):
        raise PermissionError('%s must belong to the current user and be '
                              'readable only by its owner' % fname)
    with open(fname, 'rb') as f:
        key = f.read()
    if len(key) != 32:
        raise ValueError('%s does not contain a 32 bytes key' % fname)
    return key


def is_loopback(end_point):
    # host part of tcp://host:port or tcp://host:min-max
    host = end_point.split('://', 1)[1].rsplit(':', 1)[0]
    return host == '127.0.0.1'


def _mac(key, pik):
    # HMAC-SHA256 of a pickled message (32 bytes); with SHA-NI it runs at
    # ~1.8 GB/s, much faster than the rate at which the master receives
    # the results of a real calculation
    return hmac.digest(key, pik, 'sha256')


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
    :param signed: if True, sign the messages with the key in zmq.key

    The messages are signed in zmq and slurm mode (see zmq_key); unsigned
    sockets are accepted only on 127.0.0.1.
    """
    # NB: the timeout has to be large since starting a workerpool can be
    # slow due to numba compiling everything, so you have to wait
    def __init__(self, end_point, socket_type, mode, timeout=30,
                 starmap=None, signed=False):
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
        self.key = zmq_key() if signed else None

    def __enter__(self):
        """Instantiate the underlying zmq socket"""
        # unsigned messages are unpickled without any check, so they
        # are accepted only on the local machine
        if self.key is None and not is_loopback(self.end_point):
            raise ValueError('Unsigned socket not on 127.0.0.1: %s'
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
