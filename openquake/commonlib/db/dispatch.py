# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2010-2026 GEM Foundation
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
"""Dispatch database and worker actions locally or through the WebUI."""
import os
from datetime import datetime
from urllib.parse import urlparse

import requests

from openquake.baselib import config, use_server
from openquake.baselib.workerpool import WorkerMaster
from openquake.commonlib import dbapi
from openquake.commonlib.auth import API_KEY
from openquake.commonlib.db import actions as db_actions

SIMPLE_TYPES = (str, int, float, bool, datetime, list, tuple, dict, type(None))
WORKER_ACTIONS = {
    'workers_' + action
    for action in 'start stop status restart wait kill debug'.split()
}


def _refused_host(response, server):
    # the internal API answers its errors in JSON, while Django refuses
    # with an HTML page the requests whose Host is not in ALLOWED_HOSTS:
    # in that case return an explanation instead of the page
    if (response is not None and response.status_code == 400 and
            'json' not in response.headers.get('Content-Type', '')):
        return ('the WebUI at %s refused the request: check that "%s" is '
                'listed in its ALLOWED_HOSTS (see the WebUI log)' % (
                    server, urlparse(server).hostname))


def _worker_api(action, *args):
    """Call a worker-control endpoint on the WebUI API."""
    server = os.environ.get('OQ_WEBAPI_SERVER', config.webapi.server)
    endpoint = '%s/v0/worker_%s' % (server.rstrip('/'), action[8:])
    try:
        response = requests.post(
            endpoint, json={'args': args},
            headers={'X-API-Key': API_KEY}, timeout=600)
        response.raise_for_status()
    except requests.RequestException as exc:
        raise RuntimeError('Unable to call worker endpoint %s: %s' % (
            endpoint, _refused_host(exc.response, server) or exc)) from exc
    return response.json()


def _db_api(action, *args):
    """Call a database action through the internal API endpoint."""
    server = os.environ.get('OQ_WEBAPI_SERVER', config.webapi.server)
    endpoint = '%s/v0/db/%s' % (server.rstrip('/'), action)
    try:
        response = requests.post(
            endpoint, json={'args': dbapi.to_json(args)},
            headers={'X-API-Key': API_KEY}, timeout=600)
    except requests.RequestException as exc:
        raise RuntimeError(
            'Unable to call database endpoint %s: %s' % (endpoint, exc)) from exc
    if response.status_code == 404:
        raise dbapi.NotFound
    try:
        response.raise_for_status()
    except requests.RequestException as exc:
        detail = _refused_host(response, server) or response.text
        raise RuntimeError(
            'Database action %s failed: %s' % (action, detail)) from exc
    return dbapi.from_json(response.json())


def dbcmd(action, *args):
    """
    A dispatcher to the database server.

    :param string action: database action to perform
    :param tuple args: arguments
    """
    # make sure the passed arguments are simple (i.e. not Django
    # QueryDict that cannot be deserialized without settings.py)
    for arg in args:
        if type(arg) not in SIMPLE_TYPES:
            raise TypeError(f'{arg} is not a simple type')
    if action in WORKER_ACTIONS:
        if not use_server():
            return getattr(WorkerMaster(-1), action[8:])()
        return _worker_api(action, *args)
    if not use_server():
        return getattr(db_actions, action)(dbapi.db, *args)
    return _db_api(action, *args)


def get_job(calc_id):
    """Return the database job for a calculation ID."""
    job = dbcmd('get_job', calc_id)
    if job is None:
        raise dbapi.NotFound(f'{calc_id=} missing in the database')
    return job
