# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2026, GEM Foundation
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
Aborting a job from the WebUI signals its stored process ID, which is
meaningful only on the machine where the job runs. The jobs are real
processes registered in the scratch database of the tests.
"""
import os
import signal
import socket
import subprocess
import sys
from datetime import datetime
from unittest import mock

import pytest

from openquake.commonlib import logs
from openquake.server import services, views

OTHER_HOST = 'not-' + socket.gethostname()

# a process standing for the job: it restores the default SIGINT handler,
# which is missing if the tests run with SIGINT ignored, and says when it
# is ready, so that the signal cannot arrive before the handler is set
JOB_PROCESS = '''\
import signal, time
signal.signal(signal.SIGINT, signal.default_int_handler)
print('ready', flush=True)
time.sleep(60)
'''


@pytest.fixture
def running_job(tmp_path):
    # start a process and register in the scratch database a running job
    # with its PID and the given host; return the job ID and the process
    procs, job_ids = [], []

    def start(host):
        proc = subprocess.Popen([sys.executable, '-c', JOB_PROCESS],
                                stdout=subprocess.PIPE, text=True)
        procs.append(proc)
        assert proc.stdout.readline().strip() == 'ready'
        job_id = logs.dbcmd('create_job', str(tmp_path), 'classical',
                            'abort test', 'abort-test-user', None, host)
        job_ids.append(job_id)
        logs.dbcmd('update_job', job_id,
                   {'status': 'executing', 'pid': proc.pid})
        return job_id, proc

    yield start
    for proc in procs:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        proc.stdout.close()
    for job_id in job_ids:
        # leave no running job behind for the other tests
        logs.dbcmd('set_aborted', job_id)


def test_job_on_another_host_is_not_signalled(running_job):
    job_id, proc = running_job(OTHER_HOST)
    response = services.calc_abort(job_id)
    assert OTHER_HOST in response['error']
    # a signalled process exits within milliseconds (see the next test)
    with pytest.raises(subprocess.TimeoutExpired):
        proc.wait(timeout=0.5)  # the process is still alive
    assert logs.dbcmd('get_job', job_id).status == 'executing'


@pytest.mark.parametrize('host', [socket.gethostname(), None, ''])
def test_job_on_this_host_is_signalled(running_job, host):
    job_id, proc = running_job(host)
    response = services.calc_abort(job_id)
    assert response == {'success': 'Killing job %d' % job_id}
    # killed by SIGINT on POSIX; on Windows os.kill terminates the
    # process with the signal number as exit code
    assert proc.wait(timeout=30) in (-signal.SIGINT, signal.SIGINT)
    assert logs.dbcmd('get_job', job_id).status == 'aborted'


@pytest.mark.parametrize('host, expected', [
    (socket.gethostname(), True), (None, True), ('', True),
    (OTHER_HOST, False)])
def test_is_local_host(host, expected):
    assert services.is_local_host(host) is expected


# the job list as seen by the WebUI, for a running job of this process
# started on the given host
def _listed_job(client, host):
    row = (42, 'user', 'executing', 'classical', True, 'a job',
           os.getpid(), None, None, host, datetime(2026, 1, 1), 1, '')

    def dbcmd(action, *args):
        assert action == 'get_calcs', action
        return [row]

    with mock.patch.object(views.logs, 'dbcmd', dbcmd):
        resp = client.get('/v1/calc/list', HTTP_HOST='localhost')
    assert resp.status_code == 200, resp.content
    [job] = resp.json()
    return job


@pytest.mark.django_db
def test_abort_button_only_for_jobs_of_this_host(client):
    assert _listed_job(client, socket.gethostname())['abortable']
    assert not _listed_job(client, OTHER_HOST)['abortable']
