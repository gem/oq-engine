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
Removing a job from the WebUI is refused while the job is running: it has
to be aborted first. Only the owner can remove a job, and a job that does
not exist gives 404. The jobs are registered in the scratch database of
the tests.
"""
import pytest

from openquake.commonlib import logs
from openquake.server import utils

RUNNING = ['submitted', 'executing']
NOT_RUNNING = ['created', 'complete', 'failed', 'aborted']


@pytest.fixture
def make_job(tmp_path):
    # register in the scratch database a job of the given user with the
    # given status; the jobs left at the end are removed
    jobs = []

    def make(user, status):
        job_id = logs.dbcmd('create_job', str(tmp_path), 'classical',
                            'remove test', user)
        logs.dbcmd('set_status', job_id, status)
        jobs.append((job_id, user))
        return job_id

    yield make
    for job_id, user in jobs:
        if logs.dbcmd('get_job', job_id) is not None:
            logs.dbcmd('del_calc', job_id, user, False, True)


# remove a job of the default user through the WebUI endpoint, with the
# given status; return the JSON answer and the job ID
def _remove(client, make_job, status):
    job_id = make_job(utils.get_username(None), status)
    resp = client.post('/v1/calc/%d/remove' % job_id, HTTP_HOST='localhost')
    assert resp.status_code == 200, resp.content
    return resp.json(), job_id


@pytest.mark.django_db
@pytest.mark.parametrize('status', RUNNING)
def test_running_job_is_not_removed(client, make_job, status):
    # the WebUI shows the error to the user and keeps the job in the list
    answer, job_id = _remove(client, make_job, status)
    assert answer == {
        'error': 'Job %d is running: abort it before removing it' % job_id}
    assert logs.dbcmd('get_job', job_id).status == status


@pytest.mark.django_db
@pytest.mark.parametrize('status', NOT_RUNNING)
def test_job_not_running_is_removed(client, make_job, status):
    answer, job_id = _remove(client, make_job, status)
    assert answer['success'] == str(job_id)
    assert logs.dbcmd('get_job', job_id) is None


@pytest.mark.django_db
def test_missing_job_is_not_found(client):
    # before, the answer was 200 with an error message
    resp = client.post('/v1/calc/999999999/remove', HTTP_HOST='localhost')
    assert resp.status_code == 404, resp.content
    assert resp.json() == {'error': 'Job 999999999 not found'}


@pytest.mark.django_db
def test_job_of_another_user_is_forbidden(client, make_job):
    # before, the answer was 200 with an error message naming the owner
    job_id = make_job('another_user', 'complete')
    resp = client.post('/v1/calc/%d/remove' % job_id, HTTP_HOST='localhost')
    assert resp.status_code == 403, resp.content
    assert resp.json() == {
        'error': 'Job %d can be removed only by its owner' % job_id}
    assert logs.dbcmd('get_job', job_id).status == 'complete'
