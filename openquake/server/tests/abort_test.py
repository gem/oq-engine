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
meaningful only on the machine where the job runs.
"""
import os
import signal
import socket
from datetime import datetime
from types import SimpleNamespace
from unittest import mock

import pytest

from openquake.server import services, views

PID = 12345
OTHER_HOST = 'not-' + socket.gethostname()


# run services.calc_abort on a running job with the given host, replacing
# the database and os.kill; return the response and the mocked os.kill
def _abort(host):
    job = SimpleNamespace(id=42, status='executing', pid=PID, host=host)
    answers = {'get_job': job, 'set_aborted': True}

    def dbcmd(action, *args):
        return answers[action]

    with mock.patch.object(services.logs, 'dbcmd', dbcmd), \
            mock.patch.object(services.os, 'kill') as kill:
        return services.calc_abort(job.id), kill


def test_job_on_another_host_is_not_signalled():
    response, kill = _abort(OTHER_HOST)
    kill.assert_not_called()
    assert 'error' in response
    assert OTHER_HOST in response['error']


@pytest.mark.parametrize('host', [socket.gethostname(), None, ''])
def test_job_on_this_host_is_signalled(host):
    response, kill = _abort(host)
    kill.assert_called_once_with(PID, signal.SIGINT)
    assert response == {'success': 'Killing job 42'}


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
