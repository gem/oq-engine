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

# NB: run these tests with OQ_APPLICATION_MODE=RESTRICTED (not verified yet for this file),
import os
import sys
import zlib
import json
import string
import random
import tempfile
from unittest import mock, skipIf
import django
from django.core.exceptions import ImproperlyConfigured
from django.test import override_settings
from django.urls import reverse
from datetime import datetime, timedelta
from openquake.baselib import config
from openquake.commands import db as cmd_db
from openquake.commands import engine as cmd_engine
from openquake.commands import workers as cmd_workers
from openquake.commonlib import logs
from openquake.commonlib.auth import API_KEY
from openquake.commonlib.dbapi import db
from openquake.engine import engine as engine_mod
from openquake.engine.engine import create_jobs
from openquake.server.apps import check_allowed_hosts
from openquake.server.settings import hosts_from_env
from openquake.server.tests.views_test import (
    get_or_create_user, random_string, start_webui, stop_webui)


class RestrictedModeTestCase(django.test.TransactionTestCase):

    @classmethod
    def post(cls, path, data=None):
        return cls.c.post('/v1/calc/%s' % path, data)

    @classmethod
    def get(cls, path, **data):
        return cls.c.get('/v1/calc/%s' % path, data,
                         HTTP_HOST='127.0.0.1')

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        (cls.webserver, cls.webserver_thread,
         cls.c) = start_webui()
        # emulate a multi-user installation in this process: the database
        # is reached through the WebUI server, as in db_api_test.py
        cls.old_server = config.webapi.server
        config.webapi.server = cls.c.base_url
        cls.patches = [
            mock.patch.object(mod, 'use_server', new=lambda: True)
            for mod in (logs, engine_mod, cmd_db, cmd_engine, cmd_workers)]
        for patch in cls.patches:
            patch.start()

    def setUp(self):
        self.user0, self.password0 = get_or_create_user(0)
        self.user1, self.password1 = get_or_create_user(1)
        self.user2, self.password2 = get_or_create_user(2)

    @classmethod
    def tearDownClass(cls):
        for patch in cls.patches:
            patch.stop()
        config.webapi.server = cls.old_server
        stop_webui(cls.webserver, cls.webserver_thread)
        super().tearDownClass()

    def remove_calc(self, calc_id):
        ret = self.post('%s/remove' % calc_id)
        if ret.status_code != 200:
            raise RuntimeError(
                'Unable to remove job %s:\n%s' % (calc_id, ret))

    def test_allowed_hosts(self):
        # with authentication '*' is refused, since the links sent by email
        # (e.g. to reset a password) are built from the Host of the request
        with override_settings(ALLOWED_HOSTS=['*']):
            with self.assertRaises(ImproperlyConfigured):
                check_allowed_hosts()
        with override_settings(ALLOWED_HOSTS=['example.org', 'localhost']):
            check_allowed_hosts()
        with override_settings(LOCKDOWN=False, ALLOWED_HOSTS=['*']):
            check_allowed_hosts()  # no authentication, no emails
        with mock.patch.dict(
                os.environ, {'OQ_ALLOWED_HOSTS': ' example.org, ,localhost '}):
            self.assertEqual(hosts_from_env(), ['example.org', 'localhost'])
        # a request for another host is refused, so the password reset
        # cannot be requested with a forged Host
        url = self.c.base_url + reverse('reset_password')
        resp = self.c.session.get(url, headers={'Host': 'attacker.example'})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.c.session.get(url).status_code, 200)

    def test_authentication_status(self):
        response = self.c.get('/v1/authentication/status')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'authentication_required': True})

    def test_logout(self):
        # use the in-process client, which skips the CSRF checks
        client = django.test.Client()
        self.assertTrue(client.login(username=self.user0.username,
                                     password=self.password0))
        logout_url = reverse('logout')
        # the header must contain a POST form to log out, since
        # Django >= 5.0 does not accept GET requests to log out
        resp = client.get(reverse('index'), follow=True)
        self.assertContains(
            resp, f'method="post" action="{logout_url}"')
        resp = client.get(logout_url)
        self.assertEqual(resp.status_code, 405)
        resp = client.post(logout_url)
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp['Location'].endswith('/accounts/login/'))
        # the session was closed: the engine page asks to log in again
        resp = client.get(reverse('index'))
        self.assertEqual(resp.status_code, 302)
        self.assertIn('/accounts/login/', resp['Location'])

    def test_login_redirects_to_the_requested_page(self):
        # use the in-process client, which skips the CSRF checks
        client = django.test.Client()
        resp = client.get('/engine/')
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp['Location'].endswith(
            '/accounts/login/?next=/engine/'), resp['Location'])
        resp = client.get(resp['Location'])
        self.assertContains(resp, 'name="next" value="/engine/"')
        credentials = dict(username=self.user0.username,
                           password=self.password0)
        resp = client.post('/accounts/login/', dict(credentials,
                                                    next='/engine/'))
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp['Location'], '/engine/')
        # pages of other sites are not accepted
        client.logout()
        resp = client.post('/accounts/login/', dict(
            credentials, next='https://example.com/'))
        self.assertEqual(resp.status_code, 302)
        self.assertNotIn('example.com', resp['Location'])

    def test_share_complete_job(self):
        job_dic = dict(calculation_mode='event_based',
                       description='test_share_complete_job')
        [job] = create_jobs([job_dic], user_name=self.user2.username)
        db("UPDATE job SET ?D WHERE id=?x",
           {'status': 'complete', 'is_running': 0}, job.calc_id)
        self.c.login(username=self.user2.username, password=self.password2)
        ret = self.post(f'{job.calc_id}/share')
        self.assertEqual(ret.json(),
                         {'success': f'The status of calculation {job.calc_id} was'
                                     f' changed from "complete" to "shared"'})
        self.remove_calc(job.calc_id)

    def test_share_incomplete_job(self):
        job_dic = dict(calculation_mode='event_based',
                       description='test_share_incomplete_job')
        [job] = create_jobs([job_dic], user_name=self.user2.username)
        db("UPDATE job SET ?D WHERE id=?x",
           {'status': 'created', 'is_running': 1}, job.calc_id)
        self.c.login(username=self.user2.username, password=self.password2)
        ret = self.post(f'{job.calc_id}/share')
        self.assertEqual(ret.json(),
                         {'error': f'Can not share calculation {job.calc_id} from'
                                   f' status "created"'})
        db("UPDATE job SET ?D WHERE id=?x",
           {'status': 'failed', 'is_running': 0}, job.calc_id)
        self.remove_calc(job.calc_id)

    def test_share_shared_job(self):
        job_dic = dict(calculation_mode='event_based',
                       description='test_share_shared_job')
        [job] = create_jobs([job_dic], user_name=self.user2.username)
        db("UPDATE job SET ?D WHERE id=?x",
           {'status': 'shared', 'is_running': 0}, job.calc_id)
        self.c.login(username=self.user2.username, password=self.password2)
        ret = self.post(f'{job.calc_id}/share')
        self.assertEqual(ret.json(),
                         {'success': f'Calculation {job.calc_id} was already shared'})
        self.remove_calc(job.calc_id)

    def test_unshare_complete_job(self):
        job_dic = dict(calculation_mode='event_based',
                       description='test_unshare_complete_job')
        [job] = create_jobs([job_dic], user_name=self.user2.username)
        db("UPDATE job SET ?D WHERE id=?x",
           {'status': 'complete', 'is_running': 0}, job.calc_id)
        self.c.login(username=self.user2.username, password=self.password2)
        ret = self.post(f'{job.calc_id}/unshare')
        self.assertEqual(ret.json(),
                         {'success': f'Calculation {job.calc_id} was already complete'})
        self.remove_calc(job.calc_id)

    def test_unshare_incomplete_job(self):
        job_dic = dict(calculation_mode='event_based',
                       description='test_unshare_incomplete_job')
        [job] = create_jobs([job_dic], user_name=self.user2.username)
        db("UPDATE job SET ?D WHERE id=?x",
           {'status': 'created', 'is_running': 1}, job.calc_id)
        self.c.login(username=self.user2.username, password=self.password2)
        ret = self.post(f'{job.calc_id}/unshare')
        self.assertEqual(ret.json(),
                         {'error': f'Can not force the status of calculation'
                                   f' {job.calc_id} from "created" to "complete"'})
        db("UPDATE job SET ?D WHERE id=?x",
           {'status': 'failed', 'is_running': 0}, job.calc_id)
        self.remove_calc(job.calc_id)

    def test_unshare_shared_job(self):
        job_dic = dict(calculation_mode='event_based',
                       description='test_unshare_job')
        [job] = create_jobs([job_dic], user_name=self.user2.username)
        db("UPDATE job SET ?D WHERE id=?x",
           {'status': 'shared', 'is_running': 0}, job.calc_id)
        self.c.login(username=self.user2.username, password=self.password2)
        ret = self.post(f'{job.calc_id}/unshare')
        self.assertEqual(ret.json(),
                         {'success': f'The status of calculation {job.calc_id} was'
                                     f' changed from "shared" to "complete"'})
        self.remove_calc(job.calc_id)

    def test_level_2_can_only_share_own_jobs(self):
        job_dic = dict(calculation_mode='event_based',
                       description='test_level_2_job_ownership')
        [job] = create_jobs([job_dic], user_name=self.user1.username)
        db("UPDATE job SET ?D WHERE id=?x",
           {'status': 'complete', 'is_running': 0}, job.calc_id)
        self.c.login(username=self.user2.username, password=self.password2)

        ret = self.post(f'{job.calc_id}/share')
        self.assertEqual(ret.status_code, 403)
        self.assertEqual(db('SELECT status FROM job WHERE id=?x',
                            job.calc_id)[0].status, 'complete')

        db("UPDATE job SET ?D WHERE id=?x",
           {'status': 'shared'}, job.calc_id)
        ret = self.post(f'{job.calc_id}/unshare')
        self.assertEqual(ret.status_code, 403)
        self.assertEqual(db('SELECT status FROM job WHERE id=?x',
                            job.calc_id)[0].status, 'shared')

        self.c.login(username=self.user1.username, password=self.password1)
        db("UPDATE job SET ?D WHERE id=?x",
           {'status': 'complete'}, job.calc_id)
        self.remove_calc(job.calc_id)

    def test_abort_other_users_job_is_forbidden(self):
        # user2 is not a superuser and is in no group, so it must not abort
        # the jobs of user1, nor learn whether they are running (before,
        # a job not running answered 200 with "Job N is not running")
        self.user2.is_superuser = False
        self.user2.save()
        self.user1.groups.clear()
        self.user2.groups.clear()
        job_dic = dict(calculation_mode='event_based',
                       description='test_abort_other_users_job')
        [job] = create_jobs([job_dic], user_name=self.user1.username)
        self.c.login(username=self.user2.username, password=self.password2)
        for status in ('complete', 'executing'):
            db("UPDATE job SET ?D WHERE id=?x", {'status': status},
               job.calc_id)
            ret = self.post(f'{job.calc_id}/abort')
            self.assertEqual(ret.status_code, 403, status)
            self.assertEqual(db('SELECT status FROM job WHERE id=?x',
                                job.calc_id)[0].status, status)
        # a job that does not exist
        self.assertEqual(self.post('999999999/abort').status_code, 404)
        self.c.login(username=self.user1.username, password=self.password1)
        db("UPDATE job SET ?D WHERE id=?x",
           {'status': 'complete', 'is_running': 0}, job.calc_id)
        self.remove_calc(job.calc_id)

    def test_group_permission_allows_low_level_users_to_share_own_jobs(self):
        from django.contrib.auth.models import Group, Permission
        from django.contrib.contenttypes.models import ContentType

        content_type = ContentType.objects.get(
            app_label='auth', model='permission')
        permission, _ = Permission.objects.get_or_create(
            codename='can_share_own_jobs', name='Can share own jobs',
            content_type=content_type)
        group, _ = Group.objects.get_or_create(
            name='test-can-share-own-jobs')
        group.permissions.add(permission)
        self.user1.groups.add(group)

        own_dic = dict(calculation_mode='event_based',
                       description='test_group_share_own_job')
        other_dic = dict(calculation_mode='event_based',
                         description='test_group_share_other_job')
        [own_job] = create_jobs([own_dic], user_name=self.user1.username)
        [other_job] = create_jobs([other_dic], user_name=self.user2.username)
        db("UPDATE job SET ?D WHERE id=?x",
           {'status': 'complete', 'is_running': 0}, own_job.calc_id)
        db("UPDATE job SET ?D WHERE id=?x",
           {'status': 'shared', 'is_running': 0}, other_job.calc_id)

        self.c.login(username=self.user1.username, password=self.password1)
        ret = self.post(f'{own_job.calc_id}/share')
        self.assertEqual(ret.status_code, 200)
        ret = self.post(f'{own_job.calc_id}/unshare')
        self.assertEqual(ret.status_code, 200)

        ret = self.post(f'{other_job.calc_id}/share')
        self.assertEqual(ret.status_code, 403)
        self.assertEqual(db('SELECT status FROM job WHERE id=?x',
                            other_job.calc_id)[0].status, 'shared')
        ret = self.get('list', include_shared=1)
        listed = {calc['id']: calc for calc in ret.json()}
        self.assertTrue(listed[own_job.calc_id]['can_manage_sharing'])
        self.assertFalse(listed[other_job.calc_id]['can_manage_sharing'])

        self.remove_calc(own_job.calc_id)
        self.c.login(username=self.user2.username, password=self.password2)
        self.remove_calc(other_job.calc_id)

    def test_superuser_can_share_other_users_jobs(self):
        job_dic = dict(calculation_mode='event_based',
                       description='test_superuser_share_job')
        [job] = create_jobs([job_dic], user_name=self.user1.username)
        db("UPDATE job SET ?D WHERE id=?x",
           {'status': 'complete', 'is_running': 0}, job.calc_id)
        self.user2.is_superuser = True
        self.user2.save()
        self.user2.profile.level = 1
        self.user2.profile.save()
        self.c.login(username=self.user2.username, password=self.password2)

        ret = self.post(f'{job.calc_id}/share')
        self.assertEqual(ret.status_code, 200)
        ret = self.post(f'{job.calc_id}/unshare')
        self.assertEqual(ret.status_code, 200)

        self.c.login(username=self.user1.username, password=self.password1)
        self.remove_calc(job.calc_id)

    def test_share_or_unshare_user_level_below_2(self):
        job_dic = dict(calculation_mode='event_based',
                       description='test_unshare_job_levels_below_2')
        [job] = create_jobs([job_dic], user_name=self.user1.username)
        db("UPDATE job SET ?D WHERE id=?x",
           {'status': 'complete', 'is_running': 0}, job.calc_id)

        self.c.login(username=self.user1.username, password=self.password1)
        ret = self.post(f'{job.calc_id}/share')
        self.assertEqual(ret.status_code, 403)
        ret = self.post(f'{job.calc_id}/unshare')
        self.assertEqual(ret.status_code, 403)

        self.c.login(username=self.user0.username, password=self.password0)
        ret = self.post(f'{job.calc_id}/share')
        self.assertEqual(ret.status_code, 403)
        ret = self.post(f'{job.calc_id}/unshare')
        self.assertEqual(ret.status_code, 403)

        self.c.login(username=self.user1.username, password=self.password1)
        self.remove_calc(job.calc_id)

    def test_other_users_job_is_forbidden(self):
        # user2 has level 2 but is not a superuser and is in no group, so it
        # must not see the jobs of user1 unless they are shared
        self.user2.is_superuser = False
        self.user2.save()
        self.user1.groups.clear()
        self.user2.groups.clear()
        job_dic = dict(calculation_mode='event_based',
                       description='test_other_users_job_is_forbidden')
        [job] = create_jobs([job_dic], user_name=self.user1.username)
        calc_id = job.calc_id
        db("UPDATE job SET ?D WHERE id=?x",
           {'status': 'complete', 'is_running': 0}, calc_id)
        log_paths = [f'{calc_id}/log/0:', f'{calc_id}/log/size',
                     f'{calc_id}/traceback']

        self.c.login(username=self.user2.username, password=self.password2)
        for path in log_paths + [f'{calc_id}/job_zip']:
            self.assertEqual(self.get(path).status_code, 403, path)
        ret = self.c.get(f'/engine/{calc_id}/outputs')
        self.assertEqual(ret.status_code, 403)
        # a risk calculation cannot reuse the hazard of another user
        ret = self.post('run', dict(hazard_job_id=calc_id))
        self.assertEqual(ret.status_code, 403)
        ret = self.post('run_ini', dict(job_ini='job.ini',
                                        hazard_job_id=calc_id))
        self.assertEqual(ret.status_code, 403)
        ret = self.post('run', dict(hazard_job_id='not-an-id'))
        self.assertEqual(ret.status_code, 400)
        self.assertEqual(self.get('999999999/log/size').status_code, 404)

        # once shared, the job becomes visible to the other users
        db("UPDATE job SET ?D WHERE id=?x", {'status': 'shared'}, calc_id)
        for path in log_paths:
            self.assertEqual(self.get(path).status_code, 200, path)

        # a superuser can see the job even if not shared and even with a
        # level below 2; the job.zip request gets past the level and the
        # ownership checks and fails only because there is no datastore
        db("UPDATE job SET ?D WHERE id=?x", {'status': 'complete'}, calc_id)
        self.user2.is_superuser = True
        self.user2.save()
        self.user2.profile.level = 1
        self.user2.profile.save()
        for path in log_paths:
            self.assertEqual(self.get(path).status_code, 200, path)
        self.assertEqual(self.get(f'{calc_id}/job_zip').status_code, 404)
        ret = self.get(f'{calc_id}/model_provenance')
        self.assertEqual(ret.status_code, 200)
        # the level 2 restriction on tags does not apply to superusers
        tag = 'test_superuser_tag'
        for path in [f'create_tag/{tag}', f'{calc_id}/add_tag/{tag}',
                     f'{calc_id}/set_preferred_job_for_tag/{tag}',
                     f'unset_preferred_job_for_tag/{tag}',
                     f'{calc_id}/remove_tag/{tag}', f'delete_tag/{tag}']:
            self.assertEqual(self.post(path).status_code, 200, path)
        self.user2.is_superuser = False
        self.user2.save()
        self.user2.profile.level = 2
        self.user2.profile.save()

        # the owner can always see it
        self.c.login(username=self.user1.username, password=self.password1)
        for path in log_paths:
            self.assertEqual(self.get(path).status_code, 200, path)
        self.remove_calc(calc_id)

    # TEST TAGGING
    def test_tagging_job(self):
        job_dic0 = dict(calculation_mode='event_based',
                        description='test_tagging_first_job')
        job_dic1 = dict(calculation_mode='event_based',
                        description='test_tagging_second_job')
        jobs = create_jobs([job_dic0, job_dic1], user_name=self.user2.username)
        for job in jobs:
            db("UPDATE job SET ?D WHERE id=?x",
               {'status': 'complete', 'is_running': 0}, job.calc_id)
        self.c.login(username=self.user2.username, password=self.password2)

        # try to add a tag with a blank name
        tag_name = ''
        ret = self.post(f'{jobs[0].calc_id}/add_tag/{tag_name}')
        self.assertEqual(ret.status_code, 404)
        ret = logs.dbcmd('add_tag_to_job', jobs[0].calc_id, tag_name)
        self.assertIn('error', ret)
        self.assertIn("CHECK constraint failed: LENGTH(name) > 0", ret['error'])

        # generate random tag names, 10 characters long
        first_tag = random_string(10)
        second_tag = random_string(10)
        for job in jobs:
            for tag in [first_tag, second_tag]:
                # add the same tag to the two jobs
                ret = self.post(f'{job.calc_id}/add_tag/{tag}')
                self.assertEqual(ret.status_code, 200)
                self.assertIn(f'The tag {tag} was added to job {job.calc_id}',
                              ret.content.decode('utf8'))
                # set the first job as preferred
                ret = self.post(
                    f'{job.calc_id}/set_preferred_job_for_tag/{tag}')
                self.assertEqual(ret.status_code, 200)
                # when setting the second job as preferred, the preferred flag should
                # be reset for all jobs sharing that tag and the flag should be set to
                # the second job without raising errors
                self.assertIn(f'Job {job.calc_id} was set as preferred for tag {tag}',
                              ret.content.decode('utf8'))

        # list all the available tags
        ret = self.get('list_tags')
        self.assertEqual(ret.status_code, 200)
        self.assertIn(first_tag, ret.json()['tags'])
        self.assertIn(second_tag, ret.json()['tags'])

        # get the preferred job for the tag
        ret = self.get(f'get_preferred_job_for_tag/{first_tag}')
        self.assertEqual(ret.status_code, 200)
        self.assertEqual(ret.json()['job_id'], jobs[1].calc_id)

        # list all jobs (preferred and not preferred)
        ret = self.get('list')
        self.assertEqual(ret.status_code, 200)
        n_all_jobs = len(ret.json())
        # list only the preferred jobs
        ret = self.get('list', preferred_only=1)
        self.assertEqual(ret.status_code, 200)
        n_preferred_jobs = len(ret.json())
        # NOTE: we might want to check that all the listed jobs are not preferred, but
        # it is a bit more complex, involving a query on job_tag for each
        self.assertGreater(n_all_jobs, n_preferred_jobs)
        # list only jobs that have the first tag
        ret = self.get('list', filter_by_tag=first_tag)
        self.assertEqual(ret.status_code, 200)
        # check that the query is not returning any job that doesn't have the first tag
        returned_jobs = ret.json()
        expected_jobs = [job for job in ret.json() if first_tag in job['tags']]
        self.assertGreater(len(returned_jobs), 0)
        self.assertEqual(len(returned_jobs), len(expected_jobs))

        # unset the preferred job for the first tag
        ret = self.post(f'unset_preferred_job_for_tag/{first_tag}')
        self.assertEqual(ret.status_code, 200)
        self.assertIn('success', ret.json())
        self.assertIn(f'Tag {first_tag} has no preferred job now',
                      ret.json()['success'])

        # try to re-add the same first_tag to the second job
        ret = self.post(f'{jobs[1].calc_id}/add_tag/{first_tag}')
        self.assertEqual(ret.status_code, 403)
        self.assertIn('error', ret.json())
        self.assertIn("UNIQUE constraint failed", ret.json()['error'])

        # remove the first_tag from the second job
        ret = self.post(f'{jobs[1].calc_id}/remove_tag/{first_tag}')
        self.assertEqual(ret.status_code, 200)
        self.assertIn(f'Tag {first_tag} was removed from job {jobs[1].calc_id}',
                      ret.content.decode('utf8'))

        # get the preferred job for the tag
        ret = self.get(f'get_preferred_job_for_tag/{first_tag}')
        self.assertEqual(ret.status_code, 200)
        self.assertIsNone(ret.json()['job_id'])

        # delete the jobs
        for job in jobs:
            self.remove_calc(job.calc_id)

        # delete the tags
        for tag in [first_tag, second_tag]:
            ret = self.post(f'delete_tag/{tag}')
            self.assertEqual(ret.status_code, 200)
            self.assertIn('success', ret.json())
            self.assertIn(f'Tag {tag} was deleted', ret.json()['success'])

        # the actions changing the tags do not accept GET requests
        tag_name = random_string(10)
        for path in [f'create_tag/{tag_name}', f'delete_tag/{tag_name}',
                     f'{jobs[0].calc_id}/add_tag/{tag_name}',
                     f'{jobs[0].calc_id}/remove_tag/{tag_name}',
                     f'{jobs[0].calc_id}/set_preferred_job_for_tag/{tag_name}',
                     f'unset_preferred_job_for_tag/{tag_name}']:
            self.assertEqual(self.get(path).status_code, 405, path)
        self.assertNotIn(tag_name, self.get('list_tags').json()['tags'])

        # create and delete a tag
        ret = self.post(f'create_tag/{tag_name}')
        self.assertEqual(ret.status_code, 200)
        self.assertIn('success', ret.json())
        self.assertIn(f'Tag {tag_name} was created', ret.json()['success'])
        ret = self.post(f'delete_tag/{tag_name}')
        self.assertEqual(ret.status_code, 200)
        self.assertIn('success', ret.json())
        self.assertIn(f'Tag {tag_name} was deleted', ret.json()['success'])

    def test_calc_list(self):
        """
        Create jobs with different parameters and test that /v1/calc/list
        applies filtering, ACLs, pagination, and ordering correctly.
        """
        job_defs = [
            dict(calculation_mode='event_based', description='calc_user2_complete'),
            dict(calculation_mode='classical', description='calc_user2_running'),
            dict(calculation_mode='scenario', description='calc_user1_complete'),
            dict(calculation_mode='classical', description='calc_user1_shared'),
        ]
        [job1, job2] = create_jobs(job_defs[:2], user_name=self.user2.username)
        [job3, job4] = create_jobs(job_defs[2:], user_name=self.user1.username)
        db("UPDATE job SET ?D WHERE id=?x",
           {'status': 'complete', 'is_running': 0}, job1.calc_id)
        db("UPDATE job SET ?D WHERE id=?x",
           {'status': 'running', 'is_running': 1}, job2.calc_id)
        db("UPDATE job SET ?D WHERE id=?x",
           {'status': 'complete', 'is_running': 0}, job3.calc_id)
        db("UPDATE job SET ?D WHERE id=?x",
           {'status': 'shared', 'is_running': 0}, job4.calc_id)

        # tag job1 and make it preferred
        first_tag = random_string(8)
        logs.dbcmd('add_tag_to_job', job1.calc_id, first_tag)
        logs.dbcmd('set_preferred_job_for_tag', job1.calc_id, first_tag)

        self.c.login(username=self.user2.username, password=self.password2)

        ret = self.get('list', limit=-1)
        self.assertEqual(ret.status_code, 200)
        all_jobs = ret.json()
        count_ret = self.get('list/count', limit=-1)
        self.assertEqual(count_ret.status_code, 200)
        self.assertEqual(count_ret.json(), len(all_jobs))
        job_ids = {j['id'] for j in all_jobs}
        self.assertIn(job1.calc_id, job_ids)
        self.assertIn(job2.calc_id, job_ids)
        self.assertNotIn(job3.calc_id, job_ids)  # owned by user1
        self.assertIn(job4.calc_id, job_ids)  # shared, even if ACL is off by default

        ret = self.get('list', calculation_mode='classical', include_shared=0)
        self.assertEqual(ret.status_code, 200)
        modes = {j['calculation_mode'] for j in ret.json()}
        self.assertEqual(modes, {'classical'})

        ret = self.get('list', is_running='1', include_shared=0)
        self.assertEqual(ret.status_code, 200)
        self.assertTrue(all(j['is_running'] for j in ret.json()))

        ret = self.get('list', preferred_only='1', include_shared=0)
        self.assertEqual(ret.status_code, 200)
        jobs = ret.json()
        # tags is a list of strings like ['41VG4c1B★, [74-75]', 'JB2CmvDE★, [54-55]',]
        tags = [job['tags'] for job in jobs]
        assert any(['★' in tag for tag in tags]), tags
        self.assertIn(first_tag, jobs[0]['tags'])

        ret = self.get('list', filter_by_tag=first_tag, include_shared=0)
        self.assertEqual(ret.status_code, 200)
        self.assertTrue(all(first_tag in j['tags'] for j in ret.json()))

        ret = self.get('list', user_name_like='user2', include_shared=0)
        self.assertEqual(ret.status_code, 200)
        self.assertTrue(all('user2' in j['user_name'] for j in ret.json()))

        self.c.login(username=self.user1.username, password=self.password1)
        ret = self.get('list', include_shared='1')
        shared_ids = {j['id'] for j in ret.json()}
        self.assertIn(job4.calc_id, shared_ids)

        self.c.login(username=self.user2.username, password=self.password2)
        ret_all = self.get('list', limit=10)
        all_ids = [j['id'] for j in ret_all.json()]
        self.assertGreaterEqual(len(all_ids), 2)

        ret_page1 = self.get('list', limit=1, offset=0)
        ret_page2 = self.get('list', limit=1, offset=1)
        self.assertEqual(ret_page1.status_code, 200)
        self.assertEqual(ret_page2.status_code, 200)
        page1_id = ret_page1.json()[0]['id']
        page2_id = ret_page2.json()[0]['id']
        self.assertNotEqual(page1_id, page2_id)

        ret_desc = self.get('list', limit=-1, order_by='id', order_dir='DESC')
        ret_asc = self.get('list', limit=-1, order_by='id', order_dir='ASC')
        ids_desc = [j['id'] for j in ret_desc.json()]
        ids_asc = [j['id'] for j in ret_asc.json()]
        self.assertEqual(ids_desc, list(reversed(ids_asc)))

        self.c.login(username=self.user2.username, password=self.password2)
        for job in [job1, job2]:
            self.remove_calc(job.calc_id)
        self.c.login(username=self.user1.username, password=self.password1)
        for job in [job3, job4]:
            self.remove_calc(job.calc_id)

    def test_calc_list_start_time_filter(self):
        """
        Verify that the start_time filter (?x) correctly returns only jobs
        created after a given ISO timestamp.
        """
        job_defs = [
            dict(calculation_mode='event_based', description='older_job'),
            dict(calculation_mode='classical', description='newer_job'),
        ]
        [older_job] = create_jobs([job_defs[0]], user_name=self.user2.username)
        db("UPDATE job SET ?D WHERE id=?x",
           {'status': 'complete', 'is_running': 0}, older_job.calc_id)
        [newer_job] = create_jobs([job_defs[1]], user_name=self.user2.username)
        db("UPDATE job SET ?D WHERE id=?x",
           {'status': 'complete', 'is_running': 0}, newer_job.calc_id)
        rows = db("SELECT id, start_time FROM job WHERE id IN (?X)",
                  [older_job.calc_id, newer_job.calc_id])

        # change the older timestamp to be one day older
        times = {r.id: r.start_time for r in rows}
        newer_ts = times[newer_job.calc_id]
        older_start_time = (datetime.utcnow() - timedelta(days=1)).isoformat()
        db("UPDATE job SET start_time=?x WHERE id=?x",
           older_start_time, older_job.calc_id)

        self.c.login(username=self.user2.username, password=self.password2)

        # without filtering by start time, the list should include both
        ret_all = self.get('list', include_shared='0')
        self.assertEqual(ret_all.status_code, 200)
        ids_all = {j['id'] for j in ret_all.json()}
        self.assertIn(older_job.calc_id, ids_all)
        self.assertIn(newer_job.calc_id, ids_all)

        # filtering by start time, the list should include only the newer job
        filter_date = newer_ts.date().isoformat()
        ret = self.get('list', start_time=filter_date)
        self.assertEqual(ret.status_code, 200)
        filtered_jobs = ret.json()
        ids_filtered = {j['id'] for j in filtered_jobs}
        self.assertIn(newer_job.calc_id, ids_filtered)
        self.assertNotIn(older_job.calc_id, ids_filtered)

        for job in [older_job, newer_job]:
            self.remove_calc(job.calc_id)

    # NOTE: on_same_fs is an internal feature developed in the context of
    # hybridge, so it is not a problem skipping it on windows
    @skipIf(sys.platform == 'win32', 'Causing PermissionError on Windows')
    def test_check_fs_access(self):
        with tempfile.NamedTemporaryFile(buffering=0, prefix='oq-test_') as f:
            filename = f.name
            content = bytes(''.join(random.choice(
                string.ascii_uppercase + string.digits) for _ in range(32)),
                            'utf-8')
            f.write(content)
            checksum = str(zlib.adler32(content, 0) & 0xffffffff)
            # unauthenticated request must be rejected
            resp = self.c.post('/v1/on_same_fs', {'filename': filename,
                                                  'checksum': checksum})
            self.assertEqual(resp.status_code, 403)

            resp = self.c.post('/v1/on_same_fs', {'filename': filename,
                                                  'checksum': checksum},
                               headers={'X-API-Key': API_KEY})
            self.assertEqual(resp.status_code, 200)
            resp_text_dict = json.loads(resp.content.decode('utf8'))
            self.assertTrue(resp_text_dict['success'])

    def test_check_fs_access_fail(self):
        with tempfile.NamedTemporaryFile(buffering=0, prefix='oq-test_') as f:
            filename = f.name
            content = bytes(''.join(random.choice(
                string.ascii_uppercase + string.digits) for _ in range(32)),
                            'utf-8')
            f.write(content)
            checksum = 'impossible'

            resp = self.c.post('/v1/on_same_fs', {'filename': filename,
                                                  'checksum': checksum},
                               headers={'X-API-Key': API_KEY})

            self.assertEqual(resp.status_code, 200)
            resp_text_dict = json.loads(resp.content.decode('utf8'))
            self.assertFalse(resp_text_dict['success'])
