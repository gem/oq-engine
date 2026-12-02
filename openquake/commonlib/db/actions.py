# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2016-2026 GEM Foundation
#
# OpenQuake is free software: you can redistribute it and/or modify it
# under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# OpenQuake is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with OpenQuake.  If not, see <http://www.gnu.org/licenses/>.
import os
import getpass
import operator
from datetime import datetime, timezone

from openquake.baselib import general
from openquake.hazardlib import valid
from openquake.commonlib.db.schema.upgrades import upgrader
from openquake.commonlib.db import upgrade_manager
from openquake.commonlib.dbapi import NotFound
from openquake.commonlib.outputs import DISPLAY_NAME

UTC = timezone.utc
JOB_TYPE = '''CASE
WHEN calculation_mode LIKE '%risk'
OR calculation_mode LIKE '%bcr'
OR calculation_mode LIKE '%damage'
THEN 'risk'
ELSE 'hazard'
END AS job_type
'''


def check_outdated(db):
    """
    Check if the db is outdated, called before starting anything

    :param db: a :class:`openquake.commonlib.dbapi.Db` instance
    """
    return upgrader.check_versions(db.conn)


def has_job_table(db):
    """
    Check if the job table exists in the database

    :param db: a :class:`openquake.commonlib.dbapi.Db` instance
    """
    return bool(db("SELECT name FROM sqlite_master WHERE name='job'"))


def reset_is_running(db):
    """
    Reset the flag job.is_running to False. This is called when the
    The WebUI is restarted: the idea is that it is restarted only when
    all computations are completed.

    :param db: a :class:`openquake.commonlib.dbapi.Db` instance
    """
    db("UPDATE job SET is_running=0, status='failed'"
       "WHERE is_running=1 OR status='executing'")


def keep(db, workflow_id):
    """
    Set relevant to true and drop all irrelevant workflows
    """
    cursor = db("UPDATE job SET relevant=true "
                "WHERE calculation_mode='workflow' AND id=?x", workflow_id)
    if cursor.rowcount:
        cursor = db("DELETE FROM job WHERE calculation_mode='workflow' "
                    "AND NOT relevant", workflow_id)
    return cursor.rowcount


def set_status(db, job_id, status):
    """
    Set the status 'created', 'executing', 'complete', 'failed', 'aborted'
    consistently with `is_running`.

    :param db: a :class:`openquake.commonlib.dbapi.Db` instance
    :param job_id: ID of the current job
    :param status: status string
    """
    assert status in (
        'created', 'submitted', 'executing', 'complete', 'aborted', 'failed',
        'deleted'), status
    if status in ('created', 'complete', 'failed', 'aborted', 'deleted'):
        is_running = 0
    else:  # 'executing'
        is_running = 1
    if job_id < 0:
        rows = db('SELECT id FROM job ORDER BY id DESC LIMIT ?x', -job_id)
        if not rows:
            return 0
        job_id = rows[-1].id
    cursor = db('UPDATE job SET status=?x, is_running=?x WHERE id=?x',
                status, is_running, job_id)
    return cursor.rowcount


def set_aborted(db, job_id):
    """
    Mark the job aborted only if it is still submitted or executing.

    Check and update in one SQL statement so a worker finishing between the
    abort request and this update keeps its final status. Return 1 if updated,
    or 0 if the job no longer has an eligible status or does not exist.
    """
    cursor = db("UPDATE job SET status='aborted', is_running=0 "
                "WHERE id=?x AND status IN ('submitted', 'executing')",
                job_id)
    return cursor.rowcount


def create_job(db, datadir, calculation_mode='to be set',
               description='just created', user_name=None,
               hc_id=None, host=None, workflow_id=None):
    """
    Create job for the given user, return it.

    :param db:
        a :class:`openquake.commonlib.dbapi.Db` instance
    :param datadir:
        data directory of the user who owns/started this job.
    :param calculation_mode:
        job kind
    :param description:
        description of the job
    :param user_name:
        name of the user running the job
    :param hc_id:
        ID of the parent job (if any)
    :param host:
        machine where the calculation is running (master)
    :param workflow_id:
        ID of the associated workflow, if any
    :returns:
        the job ID
    """
    # NB: is_running=1 is needed to make views_test.py happy
    job = dict(is_running=1, description=description,
               user_name=user_name or getpass.getuser(),
               calculation_mode=calculation_mode,
               ds_calc_dir=datadir, hazard_calculation_id=hc_id,
               host=host, relevant=calculation_mode != 'workflow')
    job_id = db('INSERT INTO job (?S) VALUES (?X)', job.keys(), job.values()
                ).lastrowid
    if workflow_id:
        db('UPDATE job SET workflow_id=?x WHERE id=?x', workflow_id, job_id)
    db('UPDATE job SET ds_calc_dir=?x WHERE id=?x',
       os.path.join(datadir, 'calc_%s' % job_id), job_id)
    return job_id


def import_job(db, calc_id, calc_mode, description, user_name, status,
               hc_id, datadir):
    """
    Insert a calculation inside the database, if calc_id is not taken
    """
    job = dict(id=calc_id,
               calculation_mode=calc_mode,
               description=description,
               user_name=user_name,
               hazard_calculation_id=hc_id,
               is_running=0,
               status=status,
               ds_calc_dir=os.path.join(datadir, 'calc_%s' % calc_id))
    db('INSERT INTO job (?S) VALUES (?X)', job.keys(), job.values())


def delete_uncompleted_calculations(db, user):
    """
    Delete the uncompleted calculations of the given user.

    :param db: a :class:`openquake.commonlib.dbapi.Db` instance
    :param user: user name
    """
    db("UPDATE job SET status = 'deleted' "
       "WHERE user_name=?x AND status != 'complete'", user)


def get_job(db, job_id, username=None):
    """
    If job_id is negative, return the last calculation of the current
    user, otherwise returns the job_id unchanged.

    :param db: a :class:`openquake.commonlib.dbapi.Db` instance
    :param job_id: a job ID (can be negative and can be nonexisting)
    :param username: an user name (if None, ignore it)
    :returns: a valid job or None if the original job ID was invalid
    """
    job_id = int(job_id)

    if job_id > 0:
        dic = dict(id=job_id)
        if username:
            dic['user_name'] = username
        try:
            return db('SELECT * FROM job WHERE ?A', dic, one=True)
        except NotFound:
            return

    # else negative job_id
    if username:
        joblist = db('SELECT * FROM job WHERE user_name=?x '
                     "AND status != 'deleted' ORDER BY id DESC LIMIT ?x",
                     username, -job_id)
    else:
        joblist = db("SELECT * FROM job WHERE status != 'deleted' "
                     'ORDER BY id DESC LIMIT ?x', -job_id)
    if not joblist:  # no jobs
        return
    else:
        return joblist[-1]


def get_jobs(db, job_ids):
    """
    :param db: a :class:`openquake.commonlib.dbapi.Db` instance
    :param job_ids: sequence of job IDs
    :returns: job records for the given IDs
    """
    if not job_ids:
        return []
    return db('SELECT * FROM job WHERE id IN (?X) ORDER BY id', job_ids)


def get_uncompleted_jobs(db, job_ids):
    """
    :param db: a :class:`openquake.commonlib.dbapi.Db` instance
    :param job_ids: sequence of job IDs
    :returns: jobs that are created or executing
    """
    if not job_ids:
        return []
    return db("SELECT id FROM job WHERE id IN (?X) "
              "AND status IN ('created', 'executing')", job_ids)


def get_running_jobs(db, host):
    """
    :param db: a :class:`openquake.commonlib.dbapi.Db` instance
    :param host: host name
    :returns: executing or submitted jobs on the given host
    """
    return db("SELECT * FROM job WHERE status IN ('executing', 'submitted') "
              "AND host=?x AND is_running=1 AND pid > 0 ORDER BY id", host)


def get_weight(db, job_id):
    """
    Return information about the total weight of the source model.

    :param db: a :class:`openquake.commonlib.dbapi.Db` instance
    :param job_id: a job ID
    """
    rows = db("SELECT description, message FROM log, job "
              "WHERE job_id=job.id and job.id = ?x "
              "AND message LIKE '%tot_weight%'", job_id)
    if not rows:
        return "There is no job %d" % job_id
    return rows[0]


def list_calculations(db, job_type, user_name):
    """
    Yield a summary of past calculations.

    :param db: a :class:`openquake.commonlib.dbapi.Db` instance
    :param job_type: 'hazard' or 'risk'
    :param user_name: an user name
    """
    jobs = db('SELECT *, %s FROM job WHERE user_name=?x '
              "AND job_type=?x AND status != 'deleted' ORDER BY start_time"
              % JOB_TYPE, user_name, job_type)
    out = []
    if len(jobs) == 0:
        out.append('None')
    else:
        out.append('   job_id|  calculation_mode|   status|'
                   '          start_time|                   '
                   '          description')
        for job in jobs:
            descr = job.description[:39]
            start_time = str(job.start_time)[:19]
            out.append('%9d|%18s|%9s| %s| %s' % (
                job.id, job.calculation_mode, job.status, start_time, descr))
    return out


def list_outputs(db, job_id, full=True):
    """
    List the outputs for a given
    :class:`~openquake.server.webui.models.OqJob`.

    :param db:
        a :class:`openquake.commonlib.dbapi.Db` instance
    :param job_id:
        ID of a calculation.
    :param bool full:
        If True produce a full listing, otherwise a short version
    """
    outputs = get_outputs(db, job_id)
    out = []
    if len(outputs) > 0:
        truncated = False
        out.append('  id | name')
        outs = sorted(outputs, key=operator.attrgetter('display_name'))
        for i, o in enumerate(outs):
            if not full and i >= 10:
                out.append(' ... | %d additional output(s)' % (len(outs) - 10))
                truncated = True
                break
            out.append('%4d | %s' % (o.id, o.display_name))
        if truncated:
            out.append(
                'Some outputs were not shown. You can see the full list '
                f'with the command\n`oq engine --list-outputs {job_id}`')
    return out


def get_outputs(db, job_id):
    """
    :param db:
        a :class:`openquake.commonlib.dbapi.Db` instance
    :param job_id:
        ID of a calculation.
    :returns:
        A sequence of :class:`openquake.server.webui.models.Output` objects
    """
    return db('SELECT * FROM output WHERE oq_job_id=?x', job_id)


def create_outputs(db, job_id, keysize, ds_size):
    """
    Build a correspondence between the outputs in the datastore and the
    ones in the database. Also, update the datastore size in the job table.

    :param db: a :class:`openquake.commonlib.dbapi.Db` instance
    :param job_id: ID of the current job
    :param keysize: a list of pairs (key, size_mb)
    :param ds_size: total datastore size in MB
    """
    # the WebUI should accept missing output types
    # (it happens if the WebUI is outdated)
    rows = [(job_id, DISPLAY_NAME.get(key, key), key, size)
            for key, size in keysize]
    if getpass.getuser() != 'openquake':
        # outside of the WebUI we should raise a clear error instead
        for key, size in keysize:
            if key not in DISPLAY_NAME:
                raise NameError(f'{key} is missing in DISPLAY_NAME')
    db('UPDATE job SET size_mb=?x WHERE id=?x', ds_size, job_id)
    db.insert('output', 'oq_job_id display_name ds_key size_mb'.split(), rows)


def finish(db, job_id, status):
    """
    Set the job columns `is_running`, `status`, and `stop_time`.

    :param db:
        a :class:`openquake.commonlib.dbapi.Db` instance
    :param job_id:
        ID of the current job
    :param status:
        a string such as 'complete' or 'failed'
    """
    db('UPDATE job SET ?D WHERE id=?x',
       dict(is_running=False, status=status, stop_time=datetime.now(UTC)),
       job_id)


def del_calc(db, job_id, user, delete_file=True, force=False):
    """
    Delete a calculation and all associated outputs, if possible.

    :param db: a :class:`openquake.commonlib.dbapi.Db` instance
    :param job_id: job ID, can be an integer or a string
    :param user: username
    :param delete_file: also delete the HDF5 file(s)
    :param force: delete even if there are dependent calculations
    :returns: a dict with key "success" and value indicating
        the job id of the calculation or of its ancestor, or key "error"
        and value describing what went wrong, and a list of paths of files
        to be removed
    """
    job_id = int(job_id)
    dependent = db(
        "SELECT id FROM job WHERE hazard_calculation_id=?x "
        "AND status != 'deleted'", job_id)
    job_ids = [dep.id for dep in dependent]
    if not force and job_id in job_ids:  # jobarray
        err = []
        for jid in job_ids:
            res = del_calc(db, jid, user, delete_file, force=True)
            if "error" in res:
                err.append(res["error"])
        if err:
            return {"error": ' '.join(err)}
        else:
            return {"success": 'children_of_%s' % job_id}
    elif not force and dependent:
        return {"error": 'Cannot delete calculation %d: there '
                'are calculations '
                'dependent from it: %s' % (job_id, [j.id for j in dependent])}
    try:
        owner, path = db('SELECT user_name, ds_calc_dir FROM job WHERE id=?x',
                         job_id, one=True)
    except NotFound:
        return {"error": 'Cannot delete calculation %d:'
                ' ID does not exist' % job_id}

    deleted = db("DELETE FROM job WHERE id=?x AND user_name=?x",
                 job_id, user).rowcount
    if not deleted:
        return {"error": 'Cannot delete calculation %d: it belongs to '
                '%s and you are %s' % (job_id, owner, user)}

    fnames = [f'{path}.hdf5', f'{path}_tmp.hdf5']
    # A calculation could fail before it produces a hdf5, or somebody
    # may have canceled the file, so it could not exist
    if delete_file:
        for fname in fnames:
            if os.path.isfile(fname):
                try:
                    os.remove(fname)
                except OSError as exc:  # permission error
                    return {"error": 'Could not remove %s: %s' % (fname, exc)}
    return {"success": str(job_id), "hdf5paths": fnames}


def log(db, job_id, timestamp, level, process, message):
    """
    Write a log record in the database.

    :param db:
        a :class:`openquake.commonlib.dbapi.Db` instance
    :param job_id:
        a job ID
    :param timestamp:
        timestamp to store in the log record
    :param level:
        logging level to store in the log record
    :param process:
        process ID to store in the log record
    :param message:
        message to store in the log record
    """
    try:
        db('INSERT INTO log (job_id, timestamp, level, process, message) '
           'VALUES (?X)', (job_id, timestamp, level, process, message))
    except Exception as exc:
        # not so serious to break the calculation
        print(exc)



def get_log(db, job_id):
    """
    Extract the logs as a big string

    :param db: a :class:`openquake.commonlib.dbapi.Db` instance
    :param job_id: a job ID
    """
    logs = db('SELECT * FROM log WHERE job_id=?x ORDER BY id', job_id)
    out = []
    for log in logs:
        time = str(log.timestamp)[:-4]  # strip decimals
        out.append('[%s #%d %s] %s %s' %
                   (time, job_id, log.level, log.process, log.message))
    return out


def get_output(db, output_id):
    """
    :param db: a :class:`openquake.commonlib.dbapi.Db` instance
    :param output_id: ID of an Output object
    :returns: (ds_key, calc_id, dirname)
    """
    out = db('SELECT output.*, ds_calc_dir FROM output, job '
             'WHERE oq_job_id=job.id AND output.id=?x', output_id, one=True)
    return out.ds_key, out.oq_job_id, os.path.dirname(out.ds_calc_dir)


def get_jobs_by_date(db, start_time, end_time):
    """Return the jobs started in the given half-open date interval.

    This is used by the report generator instead of exposing a generic SQL
    query action through the database dispatcher.
    """
    return db(
        'SELECT id, user_name, status, ds_calc_dir FROM job '
        'WHERE start_time >= ?x AND start_time < ?x ORDER BY stop_time',
        start_time, end_time)


def get_job_stats(db, job_id):
    """Return the timing and status information needed by a job report."""
    return db(
        "SELECT id, user_name, start_time, stop_time, status, "
        "strftime('%s', stop_time) - strftime('%s', start_time) AS duration "
        'FROM job WHERE id=?x', job_id)


def engine_version(db):
    """
    :returns: git version as seen by the db
    """
    return general.engine_version()


# ########################## upgrade operations ########################## #

def what_if_I_upgrade(db, extract_scripts):
    """
    :param db: a :class:`openquake.commonlib.dbapi.Db` instance
    :param extract_scripts: scripts to extract
    """
    return upgrade_manager.what_if_I_upgrade(
        db.conn, extract_scripts=extract_scripts)


def db_version(db):
    """
    :param db: a :class:`openquake.commonlib.dbapi.Db` instance
    """
    return upgrade_manager.db_version(db.conn)


def upgrade_db(db):
    """
    :param db: a :class:`openquake.commonlib.dbapi.Db` instance
    """
    return upgrade_manager.upgrade_db(db.conn)


# ################### used in Web UI ######################## #

def calc_info(db, calc_id):
    """
    :param db: a :class:`openquake.commonlib.dbapi.Db` instance
    :param calc_id: calculation ID
    :returns: dictionary of info about the given calculation
    """
    job = db('SELECT * FROM job WHERE id=?x', calc_id, one=True)
    fields_to_exclude = ['ds_calc_dir', 'pid']
    fields_to_stringify = ['start_time', 'stop_time']
    response_data = {}
    for field in job._fields:
        if field in fields_to_exclude or field.startswith('_'):
            continue
        val = getattr(job, field)
        if field in fields_to_stringify:
            val = str(val)
        response_data[field] = val
    return response_data


def _calcs_where(request_get_dict, allowed_users, user_acl_on, id):
    # build the main filters of get_calcs: returns the WHERE clause and
    # the query parameters, in the same order as their placeholders
    query_params = []
    filterdict = {}

    if id is not None:
        filterdict['j.id'] = id

    if 'calculation_mode' in request_get_dict:
        filterdict['j.calculation_mode'] = request_get_dict.get(
            'calculation_mode')

    if 'status' in request_get_dict:
        filterdict['j.status'] = request_get_dict.get('status')

    if 'is_running' in request_get_dict:
        is_running = request_get_dict.get('is_running')
        filterdict['j.is_running'] = valid.boolean(is_running)

    query_params.append(filterdict)

    include_shared = valid.boolean(request_get_dict.get('include_shared', 1))

    if user_acl_on:
        users_filter = "j.user_name IN (?X)"
        query_params.append(allowed_users)
    else:
        users_filter = 1

    if 'user_name_like' in request_get_dict:
        name_pattern = request_get_dict.get('user_name_like').strip()
        user_name_like_filter = "j.user_name LIKE ?x"
        query_params.append(name_pattern)
    else:
        user_name_like_filter = 1

    if 'start_time' in request_get_dict:
        # assume an ISO date string
        start_time = request_get_dict.get('start_time')
        time_filter = "j.start_time >= ?x"
        query_params.append(start_time)
    else:
        time_filter = 1

    # search by id, description and user
    if 'search' in request_get_dict:
        search = request_get_dict.get('search').strip()
        # isdigit() alone accepts non-ASCII digits like '²' (int() fails)
        # and huge numbers overflowing SQLite INTEGER (max 19 digits)
        if search.isascii() and search.isdigit() and len(search) < 19:
            search_filter = "j.id = ?x"
            query_params.append(int(search))
        else:
            search_filter = ("(j.description LIKE ?x COLLATE NOCASE "
                             "OR j.user_name LIKE ?x COLLATE NOCASE)")
            query_params.append(f'%{search}%')  # description placeholder
            query_params.append(f'%{search}%')  # user_name placeholder
    else:
        search_filter = 1

    where_clause = f"?A AND ({users_filter} AND {user_name_like_filter}"
    if include_shared:
        where_clause += " OR j.status == 'shared'"
    where_clause += f") AND {time_filter} AND j.status != 'deleted'"
    where_clause += f" AND {search_filter}"
    return where_clause, query_params


def _calcs_tag_filters(request_get_dict, where_clause, query_params):
    # add the relevant, preferred and tag filters to the WHERE clause;
    # the tag parameter is appended to query_params
    relevant_only = valid.boolean(request_get_dict.get('relevant_only', 0))
    preferred_only = int(request_get_dict.get('preferred_only', 0))
    filter_by_tag = request_get_dict.get('filter_by_tag', 0)

    if relevant_only:
        where_clause += " AND j.relevant != 0"
    if preferred_only:
        where_clause += (
            " AND j.id IN (SELECT job_id FROM job_tag WHERE is_preferred = 1)")
    if filter_by_tag and filter_by_tag != '0':
        where_clause += (
            " AND j.id IN ("
            "SELECT jt.job_id "
            "FROM job_tag jt "
            "JOIN tag tg ON tg.id = jt.tag_id "
            "WHERE tg.name = ?x"
            ")")
        query_params.append(filter_by_tag)
    return where_clause


def _calcs_order(request_get_dict):
    # return the sanitized (order_by, order_dir) for get_calcs
    allowed_sort_fields = [
        'id', 'start_time', 'user_name', 'calculation_mode', 'status',
        'description', 'size_mb']
    order_by = request_get_dict.get('order_by', 'id')
    if order_by not in allowed_sort_fields:
        order_by = 'j.id'
    order_dir = request_get_dict.get('order_dir', 'DESC').upper()
    if order_dir not in ('ASC', 'DESC'):
        order_dir = 'DESC'
    return order_by, order_dir


def get_calcs(db, request_get_dict, allowed_users, user_acl_on=False, id=None):
    """
    :param db:
        a :class:`openquake.commonlib.dbapi.Db` instance
    :param request_get_dict:
        a dictionary
    :param allowed_users:
        a list of users
    :param user_acl_on:
        if True, returns only the calculations owned by the user or the group
    :param id:
        if given, extract only the specified calculation
    :returns:
        list of tuples (id, user_name, status, calculation_mode, is_running,
                        description, pid, hazard_calculation_id, size_mb,
                        host, start_time, relevant, tags)
    """
    where_clause, query_params = _calcs_where(
        request_get_dict, allowed_users, user_acl_on, id)
    where_clause = _calcs_tag_filters(
        request_get_dict, where_clause, query_params)
    count_only = valid.boolean(request_get_dict.get('count_only', 0))
    limit = int(request_get_dict.get('limit', 100))
    offset = int(request_get_dict.get('offset', 0))
    order_by, order_dir = _calcs_order(request_get_dict)
    tags_query = "GROUP_CONCAT(tag_value, ', ') AS tags"

    # NOTE: GROUP BY j.id returns one row per job (identified by j.id), even if that
    # job has multiple tags, combining its tags into a single field using GROUP_CONCAT

    if count_only:
        query = f"SELECT COUNT(DISTINCT j.id) FROM job AS j WHERE {where_clause}"
        return db(query, *query_params, scalar=True)

    query = f"""
SELECT j.*, {tags_query}
FROM job AS j
LEFT JOIN (
    SELECT
        jt.job_id,
        CASE
            WHEN jt.is_preferred THEN t.name || '★'
            ELSE t.name
        END AS tag_value
    FROM job_tag jt
    JOIN tag t ON t.id = jt.tag_id
    ORDER BY jt.is_preferred DESC, t.name
) jt ON jt.job_id = j.id
WHERE {where_clause}
GROUP BY j.id
ORDER BY {order_by} {order_dir}, j.id {order_dir}
LIMIT {limit} OFFSET {offset}
    """

    jobs = db(query, *query_params)

    return [(job.id, job.user_name, job.status, job.calculation_mode,
             job.is_running, job.description, job.pid,
             job.hazard_calculation_id, job.size_mb, job.host,
             job.start_time, job.relevant, job.tags)
            for job in jobs]

def update_job(db, job_id, dic):
    """
    Update the given calculation record.

    :param db:
        a :class:`openquake.commonlib.dbapi.Db` instance
    :param job_id:
        a job ID
    :param dic:
        a dictionary of valid field/values for the job table
    """
    db('UPDATE job SET ?D WHERE id=?x', dic, job_id)


def share_job(db, job_id, share):
    """
    Make the job visible to all users by setting its status to 'shared'.

    :param db:
        a :class:`openquake.commonlib.dbapi.Db` instance
    :param job_id:
        a job ID
    :param share: if False, revert the status to 'complete'
    """
    new_status = 'shared' if share else 'complete'
    initial_status = db('SELECT status FROM job WHERE id=?x', job_id)[0].status
    if new_status == initial_status:
        return {'success': f'Calculation {job_id} was already {initial_status}'}
    if initial_status not in ('complete', 'shared'):
        if share:
            err_msg = (f'Can not share calculation {job_id} from'
                       f' status "{initial_status}"')
        else:
            err_msg = (f'Can not force the status of calculation {job_id}'
                       f' from "{initial_status}" to "complete"')
        return {'error': err_msg}
    shared = db('UPDATE job SET ?D WHERE id=?x',
                {'status': new_status}, job_id).rowcount
    if not shared:
        return {'error':
                f'Can not change the status of calculation {job_id}'
                f' from "{initial_status}" to "{new_status}"'}
    return {'success': f'The status of calculation {job_id} was changed'
                       f' from "{initial_status}" to "{new_status}"'}


def _get_or_create_tag_id(db, tag_name):
    rows = db("SELECT id FROM tag WHERE name = ?x", tag_name)
    if rows:
        return rows[0].id

    db("INSERT INTO tag (name) VALUES (?x)", tag_name)
    rows = db("SELECT id FROM tag WHERE name = ?x", tag_name)
    return rows[0].id


def _get_tag_id(db, tag_name):
    """
    Resolve an existing tag name to tag_id.
    Raises KeyError if the tag does not exist.
    """
    rows = db("SELECT id FROM tag WHERE name = ?x", tag_name)
    if not rows:
        raise KeyError(f"Tag '{tag_name}' does not exist")
    return rows[0].id


def add_tag_to_job(db, job_id, tag_name):
    try:
        tag_id = _get_or_create_tag_id(db, tag_name)
        db("""
INSERT INTO job_tag (job_id, tag_id, is_preferred)
VALUES (?x, ?x, 0)
           """, job_id, tag_id)
    except Exception as exc:
        return {'error': str(exc)}
    else:
        return {'success': f'The tag {tag_name} was added to job {job_id}'}


def remove_tag_from_job(db, job_id, tag_name):
    try:
        tag_id = _get_tag_id(db, tag_name)
    except KeyError:
        return {'success': f'Tag {tag_name} was not associated with job {job_id}'}
    try:
        db("""
DELETE FROM job_tag
WHERE job_id = ?x AND tag_id = ?x
        """, job_id, tag_id)
    except Exception as exc:
        return {'error': str(exc)}
    else:
        return {'success': f'Tag {tag_name} was removed from job {job_id}'}


def set_preferred_job_for_tag(db, job_id, tag_name):
    if not db('SELECT id FROM job WHERE id=?x', job_id):
        return {'error': f'Job {job_id} does not exist'}
    try:
        tag_id = _get_or_create_tag_id(db, tag_name)

        db("BEGIN")
        # the connection is in autocommit mode, so if a statement fails the
        # transaction must be rolled back explicitly, otherwise it stays open
        # and every following write on the same connection fails
        try:
            db("""
UPDATE job_tag
SET is_preferred = 0
WHERE tag_id = ?x AND is_preferred = 1
            """, tag_id)

            db("""
INSERT INTO job_tag (job_id, tag_id, is_preferred)
VALUES (?x, ?x, 1)
ON CONFLICT(job_id, tag_id) DO UPDATE
SET is_preferred = 1
            """, job_id, tag_id)
        except Exception:
            db("ROLLBACK")
            raise

        db("COMMIT")

    except Exception as exc:
        return {'error': str(exc)}
    else:
        return {'success': f'Job {job_id} was set as preferred for tag {tag_name}'}


def unset_preferred_job_for_tag(db, tag_name):
    try:
        rows = db("SELECT id FROM tag WHERE name = ?x", tag_name)
        if not rows:
            return {'success': f'Tag {tag_name} has no preferred job now'}

        tag_id = rows[0].id

        db("""
UPDATE job_tag
SET is_preferred = 0
WHERE tag_id = ?x AND is_preferred = 1
        """, tag_id)

    except Exception as exc:
        return {'error': str(exc)}
    else:
        return {'success': f'Tag {tag_name} has no preferred job now'}


def get_preferred_job_for_tag(db, tag_name):
    try:
        ret = db("""
SELECT j.*
FROM job AS j
JOIN job_tag jt ON j.id = jt.job_id
JOIN tag t ON t.id = jt.tag_id
WHERE t.name = ?x AND jt.is_preferred = 1
        """, tag_name)

    except Exception as exc:
        return {'error': str(exc)}
    else:
        if len(ret) == 0:
            return {'success': 'ok', 'job_id': None}
        elif len(ret) == 1:
            return {'success': 'ok', 'job_id': ret[0].id}
        else:
            return {'error': f'Unexpected multiple preferred jobs for tag {tag_name}'}


def create_tag(db, name):
    try:
        rows = db("SELECT id FROM tag WHERE name = ?x", name)
        if rows:
            return {'success': f'Tag {name} already exists'}
        db("INSERT INTO tag (name) VALUES (?x)", name)
    except Exception as exc:
        return {'error': str(exc)}
    else:
        return {'success': f'Tag {name} was created'}


def delete_tag(db, name):
    try:
        rows = db("SELECT id FROM tag WHERE name = ?x", name)
        if not rows:
            return {'success': f'Tag {name} does not exist'}

        tag_id = rows[0].id

        db("""
DELETE from tag
WHERE id = ?x
        """, tag_id)

    except Exception as exc:
        return {'error': str(exc)}
    else:
        return {'success': f'Tag {name} was deleted'}


def list_tags(db):
    rows = db("SELECT name FROM tag ORDER BY name")
    tags = [row.name for row in rows]
    # used by the WebUI to hide the Tags column when no job has a tag
    any_tagged_job = bool(db(
        "SELECT EXISTS (SELECT 1 FROM job_tag AS jt "
        "JOIN job AS j ON j.id = jt.job_id WHERE j.status != 'deleted')",
        scalar=True))
    return {'success': 'ok', 'tags': tags, 'any_tagged_job': any_tagged_job}


def update_parent_child(db, parent_child):
    """
    Set hazard_calculation_id (parent) on a job_id (child)
    """
    db('UPDATE job SET hazard_calculation_id=?x WHERE id=?x',
       *parent_child)


def get_log_slice(db, job_id, start, stop):
    """
    Get a slice of the calculation log as a JSON list of rows

    :param db:
        a :class:`openquake.commonlib.dbapi.Db` instance
    :param job_id:
        a job ID
    :param start:
        start of the slice
    :param stop:
        end of the slice (the last element is excluded)
    """
    start = int(start)
    stop = int(stop)
    limit = -1 if stop == 0 else stop - start
    logs = db('SELECT * FROM log WHERE job_id=?x '
              'ORDER BY id LIMIT ?s OFFSET ?s',
              job_id, limit, start)
    # NB: .isoformat() returns a string like '2016-08-29T15:42:34.984756'
    # we consider only the first 22 characters, i.e. '2016-08-29T15:42:34.98'
    return [[log.timestamp.isoformat()[:22], log.level,
             log.process, log.message] for log in logs]


def get_log_size(db, job_id):
    """
    Get a slice of the calculation log as a JSON list of rows.

    :param db:
        a :class:`openquake.commonlib.dbapi.Db` instance
    :param job_id:
        a job ID
    """
    return db('SELECT count(id) FROM log WHERE job_id=?x', job_id,
              scalar=True)


def get_traceback(db, job_id):
    """
    Return the traceback of the given calculation as a list of lines.
    The list is empty if the calculation was successful.

    :param db:
        a :class:`openquake.commonlib.dbapi.Db` instance
    :param job_id:
        a job ID
    """
    log = db("SELECT message FROM log WHERE job_id=?x AND level='ERROR'",
             job_id)
    if not log:
        return []
    response_data = log[-1].message.splitlines()
    return response_data


def get_result(db, result_id):
    """
    :param db:
        a :class:`openquake.commonlib.dbapi.Db` instance
    :param result_id:
        a result ID
    :returns: (job_id, job_status, datadir, datastore_key)
    """
    job = db('SELECT job.*, ds_key FROM job, output WHERE '
             'oq_job_id=job.id AND output.id=?x', result_id, one=True)
    return (job.id, job.status, job.user_name,
            os.path.dirname(job.ds_calc_dir), job.ds_key)


def get_results(db, job_id):
    """
    :param db:
        a :class:`openquake.commonlib.dbapi.Db` instance
    :param job_id:
        a job ID
    :returns: (datadir, datastore_keys)
    """
    ds_calc_dir = db('SELECT ds_calc_dir FROM job WHERE id=?x', job_id,
                     scalar=True)
    datadir = os.path.dirname(ds_calc_dir)
    return datadir, [output.ds_key for output in get_outputs(db, job_id)]


def get_distinct_filter_values(db, allowed_users, user_acl_on=False):
    """
    Return the distinct values of calculation_mode and status of the
    calculations visible to the user, used to populate the filter dropdowns.

    :param db: a :class:`openquake.commonlib.dbapi.Db` instance
    :param allowed_users: a list of user names
    :param user_acl_on:
        if True, consider only the calculations owned by the allowed users
        or shared, consistently with get_calcs
    :returns: dict with keys 'calculation_modes' and 'statuses'
    """
    # deleted calculations are never listed, so they must not be offered
    where = "status != 'deleted'"
    params = []
    if user_acl_on:
        where += " AND (user_name IN (?X) OR status == 'shared')"
        params.append(allowed_users)
    calc_modes = [r.calculation_mode for r in db(
        "SELECT DISTINCT calculation_mode FROM job WHERE " + where +
        " AND calculation_mode IS NOT NULL AND calculation_mode != '' "
        "ORDER BY calculation_mode", *params)]
    statuses = [r.status for r in db(
        "SELECT DISTINCT status FROM job WHERE " + where +
        " AND status IS NOT NULL AND status != '' "
        "ORDER BY status", *params)]
    return {'calculation_modes': calc_modes, 'statuses': statuses}


# ############################### db commands ########################### #

class List(list):
    _fields = ()


def get_executing_jobs(db):
    """
    :param db:
        a :class:`openquake.commonlib.dbapi.Db` instance
    :returns:
        a List of job records for executing/submitted jobs
    """
    fields = 'id,pid,user_name,calculation_mode,description'
    running = List()
    running._fields = fields.split(',')
    query = (f'''-- executing jobs
SELECT {fields} FROM job WHERE status IN ('executing', 'submitted')
AND is_running=1 ORDER BY id desc''')
    running.extend(db(query))
    return running


def get_calc_ids(db, user):
    """
    :returns: calculation IDs of the given user
    """
    return [r.id for r in db('SELECT id FROM job WHERE user_name=?x', user)]


def get_longest_jobs(db):
    """
    :param db:
        a :class:`openquake.commonlib.dbapi.Db` instance
    :returns:
        (id, user_name, days) tuples
    """
    query = '''-- completed jobs taking more than one hour
SELECT id, user_name, julianday(stop_time) - julianday(start_time) AS days
FROM job WHERE status='complete' AND days > 0.04 ORDER BY days desc'''
    return db(query)


def find(db, description):
    """
    :param db:
        a :class:`openquake.commonlib.dbapi.Db` instance
    :param description:
        job description, used in a case-insensitive LIKE clause
    """
    query = '''-- completed jobs
SELECT id, description, user_name,
  (julianday(stop_time) - julianday(start_time)) * 24 AS hours
FROM job WHERE status='complete' AND description LIKE lower(?x)
ORDER BY julianday(stop_time) - julianday(start_time)'''
    return db(query, description.lower())


# checksums

def update_job_checksum(db, job_id, checksum):
    """
    :param db:
        a :class:`openquake.commonlib.dbapi.Db` instance
    :param job_id:
        job ID
    :param checksum:
        the checksum (32 bit integer)
    """
    updated = db('UPDATE checksum SET job_id=?x WHERE hazard_checksum=?x',
                 job_id, checksum).rowcount
    if not updated:  # the checksum is new
        db('INSERT INTO checksum (job_id, hazard_checksum) VALUES (?x, ?x)',
           job_id, checksum)


def get_checksum_from_job(db, job_id):
    """
    :param db:
        a :class:`openquake.commonlib.dbapi.Db` instance
    :param job_id:
        job ID
    :returns:
        the value of the checksum or 0
    """
    checksum = db('SELECT hazard_checksum FROM checksum WHERE job_id=?x',
                  job_id, scalar=True)
    return checksum


def get_job_id_from_checksum(db, checksum):
    """
    :param db:
        a :class:`openquake.commonlib.dbapi.Db` instance
    :param checksum:
        the checksum (32 bit integer)
    :returns:
        the job ID or 0
    """
    jobs = db('SELECT job_id FROM checksum WHERE hazard_checksum=?x',
              checksum)
    return jobs[0].job_id if jobs else 0


def get_job_from_checksum(db, checksum):
    """
    :param db:
        a :class:`openquake.commonlib.dbapi.Db` instance
    :param job_id:
        job ID
    :returns:
        the job associated to the checksum or None
    """
    # there is an UNIQUE constraint both on hazard_checksum and job_id
    jobs = db('SELECT job.* FROM job, checksum WHERE hazard_checksum=?x '
              'AND job.id=job_id AND status == "complete"', checksum)
    if not jobs:
        return
    return jobs[0]
