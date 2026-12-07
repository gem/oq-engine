# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2017-2023, GEM Foundation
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
import sys
import time
import socket
import pickle
import signal
import shutil
import logging
import getpass
import functools
import subprocess
from datetime import timezone
from concurrent.futures import ProcessPoolExecutor
import psutil
from openquake.baselib import (
    DotDict, zeromq as z, general, performance, parallel, config, sap,
    get_datadir)
try:
    from setproctitle import setproctitle
except ImportError:
    def setproctitle(title):
        "Do nothing"

UTC = timezone.utc


def get_zworkers(job_id):
    """
    :returns: DotDict str->str with keys ctrl_port and host_cores
    """
    dist = parallel.oq_distribute()
    if dist == 'zmq':
        return config.zworkers
    elif dist == 'slurm':
        calc_dir = parallel.calc_dir(job_id)
        try:
            with open(os.path.join(calc_dir, 'hostcores')) as f:
                hostcores = f.read()
        except FileNotFoundError:
            hostcores = ''
        return DotDict(ctrl_port=config.zworkers['ctrl_port'],
                       host_cores=hostcores.replace('\n', ',').rstrip(','))
    return {}


def ssh_args(host_cores):
    """
    :param host_cores: list of triples (host, ctrl_port, num_cores)
    :yields: quadruples (hostIP, ctrl_port, num_cores, [ssh remote python
             command])
    """
    user = getpass.getuser()
    if os.environ.get('OQ_WORKERPOOL_ERROR'):
        # can be set in CI to emulate a bug in ssh_args
        raise RuntimeError('Testing a bug in ssh_args')
    for host, port, cores in host_cores:
        if host == '127.0.0.1':  # localhost
            yield host, port, cores, [sys.executable]
        else:
            yield host, port, cores, [
                'ssh', '-f', '-T', user + '@' + host, sys.executable]


class WorkerMaster(object):
    """
    :param zworkers: dictionary with keys host_keys and ctrl_port
    """
    def __init__(self, zworkers, receiver_ports=None):
        if isinstance(zworkers, int):  # passed job_id
            self.zworkers = get_zworkers(zworkers)
        else:  # passed dictionary of strings
            self.zworkers = zworkers
        # NB: receiver_ports is not used but needed for compliance
        self.ctrl_port = int(self.zworkers['ctrl_port'])
        self.host_cores = (
            [parallel.parse_hostcore(hc, self.ctrl_port)
             for hc in self.zworkers['host_cores'].split(',')]
            if self.zworkers['host_cores'] else [])
        self.popens = []

    def _running(self):
        """
        :yields: (host, port, ctrl_url) for the workerpools already running
        """
        for host, port, _ in self.host_cores:
            if general.socket_ready((host, port)):
                yield host, port, 'tcp://%s:%s' % (host, port)

    def start(self):
        """
        Start multiple workerpools on remote servers via ssh and/or a single
        workerpool on localhost.
        """
        starting = []
        for host, port, cores, args in ssh_args(self.host_cores):
            if general.socket_ready((host, port)):
                print('%s:%s already running' % (host, port))
                continue
            args += ['-m', 'openquake.baselib.workerpool', cores,
                     '--ctrl-port', str(port)]
            if host != '127.0.0.1':
                print('%s: if it hangs, check the ssh keys' % ' '.join(args))
            self.popens.append(subprocess.Popen(args))
            starting.append(host)
        return 'starting %s' % starting

    def stop(self):
        """
        Send a "stop" command to all worker pools
        """
        stopped = []
        for host, _port, ctrl_url in self._running():
            with z.Socket(ctrl_url, z.zmq.REQ, 'connect') as sock:
                try:
                    print(sock.send('stop'))
                except z.TimeoutError:
                    pass  # workerpool dead for some reason
                stopped.append(host)
        for popen in self.popens:
            # the workerpool needs time to shut down its process pool,
            # otherwise its semaphores leak: terminate only if it hangs
            try:
                popen.wait(timeout=10)
            except subprocess.TimeoutExpired:
                popen.terminate()
                # since we are not consuming any output from the spawned
                # process we must call wait() after terminate() to have
                # Popen() fully deallocate the process file descriptors,
                # otherwise zombies will arise
                popen.wait()
        self.popens = []
        return 'stopped %s' % stopped

    def kill(self):
        """
        Send a "killall" command to all worker pools to cleanup everything
        in case of hard out of memory situations
        """
        killed = []
        for host, _port, _cores, args in ssh_args(self.host_cores):
            args = args[:-1] + ['killall', '-r', 'oq-zworker|multiprocessing']
            print(' '.join(args))
            subprocess.run(args)
            killed.append(host)
        return 'killed %s' % killed

    def status(self):
        """
        :returns: a list [(host:port, running, total), ...]
        """
        executing = []
        for host, port, ctrl_url in self._running():
            with z.Socket(ctrl_url, z.zmq.REQ, 'connect') as sock:
                running = len(sock.send('get_executing').split())
                total = sock.send('get_num_workers')
                executing.append(('%s:%s' % (host, port), running, total))
        return executing

    def send_jobs(self):
        """
        Send an asynchronous "run_jobs" command to the first WorkerPool
        """
        host, port, _cores = self.host_cores[0]
        ctrl_url = 'tcp://%s:%s' % (host, port)
        with z.Socket(ctrl_url, z.zmq.REQ, 'connect') as sock:
            return sock.send('run_jobs')

    def wait(self, seconds=120):
        """
        Wait until all workers are active
        """
        num_hosts = len(self.zworkers['host_cores'].split(','))
        for _ in range(seconds):
            time.sleep(1)
            status = self.status()
            if len(status) == num_hosts and all(
                    total for host, running, total in status):
                break
        else:
            raise z.TimeoutError(status)
        return status

    def restart(self):
        """
        Stop and start again
        """
        for _host, _port, ctrl_url in self._running():
            with z.Socket(ctrl_url, z.zmq.REQ, 'connect', timeout=120) as sock:
                sock.send('restart')
        return 'restarted'

    def debug(self):
        """
        Start the workers, run a debug job, print some info and stop
        """
        self.start()
        fname = parallel.throwaway_fname()
        objdir = parallel.new_objdir(fname, 'zmq-debug')
        try:
            mon = performance.Monitor(
                'zmq-debug', database_host=config.server.host)
            mon.inject = True
            mon.objdir = objdir
            rec_host = (config.server.receiver_host or config.server.host
                        or '127.0.0.1')
            receiver = 'tcp://%s:%s' % (
                rec_host, config.server.receiver_ports)
            ntasks = len(self.host_cores) * 2
            task_no = 0
            decoder = functools.partial(parallel.read_pik, objdir)
            with z.Socket(receiver, z.zmq.PULL, 'bind',
                          decoder=decoder) as pull:
                mon.backurl = 'tcp://%s:%s' % (rec_host, pull.port)
                for host, port, _ in self.host_cores:
                    url = 'tcp://%s:%s' % (host, port)
                    print('Sending to', url)
                    with z.Socket(url, z.zmq.REQ, 'connect') as sock:
                        for i in range(2):
                            msg = 'executing task #%d' % task_no
                            task = (debug_task, (msg,), task_no, mon)
                            sock.send(['task', parallel.write_pik(
                                objdir, task)])
                            task_no += 1
                results = list(get_results(pull, ntasks))
                print(f'{results=}')
        finally:
            self.stop()
            shutil.rmtree(fname[:-5], ignore_errors=True)
        return 'debugged'


def get_results(socket, n):
    for res in socket:
        if n == 0:
            return
        elif res.msg != 'TASK_ENDED':
            yield res.get()
            n -= 1


def debug_task(msg, mon):
    """
    Trivial task useful for debugging
    """
    print(socket.gethostname(), msg)
    # while True: pass
    return mon.task_no


# the tasks are pickle files in the object directories of the data directory,
# i.e. <datadir>/calc_*/<name>_<uuid>/<uuid>.pik; the name comes from the
# socket, so only this layout is accepted, and the file is removed after use
def _read_task(path):
    root = os.path.realpath(get_datadir())
    parts = []
    if isinstance(path, str) and os.path.isabs(path):
        parts = os.path.relpath(os.path.realpath(path), root).split(os.sep)
    if (len(parts) != 3 or not parts[0].startswith('calc_') or
            not parts[2].endswith('.pik')):
        raise ValueError('invalid task file: %r' % (path,))
    real = os.path.realpath(path)
    # Users with write access to oqdata are trusted to submit pickle files.
    with open(real, 'rb') as f:
        task = pickle.load(f)
    os.remove(real)
    return task


class WorkerPool(object):
    """
    A pool of workers accepting various commands.

    :param ctrl_url: zmq address of the control socket
    :param num_workers: the number of workers (or -1)
    """
    def __init__(self, ctrl_port=1909, num_workers=-1, job_id=0):
        self.job_id = job_id
        self.ctrl_port = ctrl_port
        if num_workers == -1:
            try:
                self.num_workers = len(psutil.Process().cpu_affinity())
            except AttributeError:  # missing cpu_affinity on macOS
                self.num_workers = psutil.cpu_count()
        else:
            self.num_workers = num_workers
        self.calc_dir = parallel.calc_dir(job_id)
        self.pid = os.getpid()
        self.futures = set()

    def start(self):
        """
        Start worker processes and a control loop
        """
        self.hostname = socket.gethostname()
        if self.job_id:
            # save the hostname in calc_XXX/hostcores
            if parallel.oq_distribute() == 'slurm':
                fname = os.path.join(self.calc_dir, 'hostcores')
                line = f'{self.hostname} {self.num_workers}'
                print(f'Writing {line} on {fname}')
                with open(fname, 'a') as f:
                    f.write(line + '\n')

        print(f'Starting oq-zworkerpool on {self.hostname}', file=sys.stderr)
        setproctitle('oq-zworkerpool')
        self.pool = ProcessPoolExecutor(
            self.num_workers, general.mp, parallel.init_worker,
            ('oq-zworker',))
        # start control loop accepting the commands stop
        ctrl_url = 'tcp://0.0.0.0:%s' % self.ctrl_port
        try:
            with z.Socket(ctrl_url, z.zmq.REP, 'bind') as ctrlsock:
                for cmd in ctrlsock:
                    try:
                        reply = self._handle_command(cmd)
                    except (IndexError, TypeError, ValueError, OSError) as exc:
                        logging.warning('Rejected worker command: %s', exc)
                        reply = 'invalid command'
                    ctrlsock.send(reply)
                    if cmd == 'stop' and reply.startswith('stopping'):
                        break
        finally:
            self.stop()

    def stop(self):
        """
        Terminate the pool
        """
        if hasattr(self.pool, '_processes') and self.pool._processes:
            for proc in self.pool._processes.values():
                proc.terminate()
        self.pool.shutdown()
        self.futures.clear()
        return 'WorkerPool on %s stopped' % self.hostname

    def _handle_command(self, cmd):
        # Validate task requests before indexing or submitting their payload.
        if cmd == 'stop':
            return f'stopping pid={self.pid}'
        if cmd == 'restart':
            self.stop()
            self.pool = ProcessPoolExecutor(
                self.num_workers, general.mp, parallel.init_worker,
                ('oq-zworker',))
            return 'restarted'
        if cmd == 'getpid':
            return self.pid
        if cmd == 'get_num_workers':
            return self.num_workers
        if cmd == 'get_executing':
            return ' '.join(sorted(f.task_id for f in self.futures))
        if cmd == 'run_jobs':
            pik = os.path.join(self.calc_dir, 'jobs.pik')
            subprocess.Popen(['python', '-m', 'openquake.engine.engine', pik])
            return 'started %d' % self.job_id
        if cmd == 'memory_gb':
            return performance.memory_gb(self.pool._processes)
        if (isinstance(cmd, list) and len(cmd) == 2 and
                cmd[0] == 'task' and isinstance(cmd[1], str)):
            task = _read_task(cmd[1])
            if not isinstance(task, (tuple, list)) or len(task) != 4:
                raise ValueError('invalid task payload')
            _func, _args, taskno, mon = task
            fut = self.pool.submit(parallel.safely_call, *task)
            fut.task_id = f'{mon.calc_id}-{taskno}'
            self.futures.add(fut)
            fut.add_done_callback(self.futures.discard)
            return 'submitted'
        return 'unknown command'


def workerpool(num_workers: int=-1, job_id: int=0, *, ctrl_port: int=0):
    """
    Start a workerpool with the given number of workers.
    """
    # The workerpool is controlled through ZMQ. It must not react to the
    # SIGINT sent to the foreground process group with the engine.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    if hasattr(signal, 'SIGHUP'):
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
    # 0 means use the ctrl_port in the configuration
    port = ctrl_port or int(config.zworkers['ctrl_port'])
    # NB: unexpected errors will appear in the worker service log
    wpool = WorkerPool(port, num_workers, job_id)
    wpool.start()

workerpool.num_workers = dict(help='number of cores to use')
workerpool.job_id = dict(help='associated job, if any')
workerpool.ctrl_port = dict(help='ZMQ control port (0 means from config)')


if __name__ == '__main__':
    sap.run(workerpool)
