# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2015-2026 GEM Foundation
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


import os
import glob
import sys
import json
import tempfile
import string
import unittest
import secrets
import csv
import logging
from unittest.mock import patch

import django
from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client, override_settings
from django.conf import settings
from django.db import connection
from openquake.commonlib import dbapi
from openquake.baselib import config
from openquake.calculators.base import get_aelo_version
from openquake.commonlib.oqvalidation import OqParam, ASCE_VERSIONS
from openquake.commonlib.logs import dbcmd
from openquake.server.tests.views_test import EngineServerTestCase
from openquake.server.views import get_disp_val

django.setup()
try:
    User = get_user_model()
except RuntimeError:
    raise unittest.SkipTest('Use Django to run such tests')


class _AeloJobTestCase(django.test.TransactionTestCase):

    def setUp(self):
        super().setUp()
        connection.ensure_connection()
        # Use the Django test database for both jobs and user accounts.
        self.db = dbapi.Db(None, ':memory:')
        self.db.local.conn = connection.connection
        local_db = patch('openquake.commonlib.dbapi.db', self.db)
        local_db.start()
        self.addCleanup(local_db.stop)
        local_mode = patch.dict(os.environ, OQ_DATABASE='127.0.0.1')
        local_mode.start()
        self.addCleanup(local_mode.stop)
        dbcmd('upgrade_db')
        self.user = User.objects.create_user(
            username='job-test-user', password='test-password')
        self.client = Client(HTTP_HOST='127.0.0.1')
        self.client.force_login(self.user)
        datadir = tempfile.TemporaryDirectory()
        self.addCleanup(datadir.cleanup)
        self.job_id = self._create_job(datadir.name, self.user.username)
        self.other_job_id = self._create_job(datadir.name, 'other_user')

    def _create_job(self, datadir, owner):
        # These checks need job records without starting calculations.
        job_id = dbcmd('create_job', datadir, 'classical', 'job of ' + owner,
                       owner)
        self.addCleanup(dbcmd, 'del_calc', job_id, owner)
        dbcmd('update_job', job_id, {'is_running': False})
        return job_id


class AeloJobListTestCase(_AeloJobTestCase):

    def test_start_time_preserves_user_filter(self):
        response = self.client.get(
            '/v1/calc/list', {'start_time': "x' OR 1=1 --"})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(self.other_job_id,
                         [job['id'] for job in response.json()])

    def test_start_time_preserves_selected_table(self):
        values = {
            'id': 'id', 'description': 'password', 'user_name': 'username',
            'calculation_mode': "'classical'", 'status': "'complete'",
            'is_running': '0', 'start_time': "'2000-01-01 00:00:00'",
            'relevant': '1', 'ds_calc_dir': "''", 'pid': '0'}
        columns = self.db('PRAGMA table_info(job)')
        selected = ', '.join(values.get(col.name, 'NULL') for col in columns)
        start_time = "x' UNION SELECT %s, NULL FROM auth_user --" % selected
        response = self.client.get('/v1/calc/list', {'start_time': start_time})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b'pbkdf2', response.content)

    def test_start_time_returns_own_jobs(self):
        response = self.client.get(
            '/v1/calc/list', {'start_time': '2000-01-01'})
        self.assertEqual(response.status_code, 200)
        job_ids = [job['id'] for job in response.json()]
        self.assertIn(self.job_id, job_ids)
        self.assertNotIn(self.other_job_id, job_ids)


class AeloJobAccessTestCase(_AeloJobTestCase):

    def _job_urls(self, job_id):
        # Include both API details and browser output pages.
        return ['/v1/calc/%s/log/0:' % job_id,
                '/v1/calc/%s/log/size' % job_id,
                '/v1/calc/%s/traceback' % job_id,
                '/engine/%s/outputs' % job_id,
                '/engine/%s/outputs_aelo' % job_id]

    def test_other_user_jobs_are_forbidden(self):
        self.client.raise_request_exception = False
        for url in self._job_urls(self.other_job_id):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 403)

    def test_unknown_jobs_are_not_found(self):
        missing_id = self.other_job_id + 1000000
        self.assertIsNone(dbcmd('get_job', missing_id))
        self.client.raise_request_exception = False
        for url in self._job_urls(missing_id):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 404)

    def _assert_log_access(self, job_id):
        # Logs and tracebacks do not require a calculated datastore.
        for suffix in ('log/0:', 'traceback'):
            url = '/v1/calc/%s/%s' % (job_id, suffix)
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 200)

    def test_owner_can_read_logs(self):
        self._assert_log_access(self.job_id)

    def test_group_member_can_read_logs(self):
        owner = User.objects.create_user(username='other_user')
        group = Group.objects.create(name='job-test-group')
        self.user.groups.add(group)
        owner.groups.add(group)
        self._assert_log_access(self.other_job_id)

    def test_superuser_can_read_logs(self):
        self.user.is_superuser = True
        self.user.save()
        self._assert_log_access(self.other_job_id)

    def test_shared_job_logs_are_accessible(self):
        dbcmd('update_job', self.other_job_id, {'status': 'shared'})
        self._assert_log_access(self.other_job_id)


class AeloJobTagsTestCase(_AeloJobTestCase):

    def setUp(self):
        super().setUp()
        # the tag pages are otherwise shown only to level 2 and superusers
        self.user.is_superuser = True
        self.user.save()
        self.client.raise_request_exception = False

    def test_tag_urls_are_not_found(self):
        urls = ['/v1/calc/list_tags',
                '/v1/calc/create_tag/test-tag',
                '/v1/calc/delete_tag/test-tag',
                '/v1/calc/%s/add_tag/test-tag' % self.job_id,
                '/v1/calc/%s/remove_tag/test-tag' % self.job_id,
                '/v1/calc/%s/set_preferred_job_for_tag/test-tag'
                % self.job_id,
                '/v1/calc/unset_preferred_job_for_tag/test-tag',
                '/v1/calc/get_preferred_job_for_tag/test-tag',
                '/tagadmin/']
        for url in urls:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 404)

    def test_job_list_page_has_no_tag_controls(self):
        response = self.client.get('/engine/')
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'tag_selector')
        self.assertNotContains(response, 'Manage tags')


class EngineServerAeloModeTestCase(EngineServerTestCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        dbcmd('reset_is_running')  # cleanup stuck calculations
        cls.job_ids = []
        env = os.environ.copy()
        env['OQ_DISTRIBUTE'] = 'no'
        username = 'django-test-user'
        email = 'django-test-user@email.test'
        password = ''.join((secrets.choice(
            string.ascii_letters + string.digits + string.punctuation)
            for i in range(8)))
        cls.user, created = User.objects.get_or_create(
            username=username, email=email)
        if created:
            cls.user.set_password(password)
            cls.user.save()
        cls.c = Client()
        cls.c.login(username=username, password=password)

    @classmethod
    def tearDownClass(cls):
        try:
            cls.wait()
        finally:
            cls.user.delete()
        super().tearDownClass()

    def aelo_run_then_remove(self, params, failure_reason=None):
        with tempfile.TemporaryDirectory() as email_dir:
            # FIXME: EMAIL_FILE_PATH is ignored. This would cause concurrency
            # issues in case tests run in parallel, because we are checking the
            # last email that was created instead of the only email created in
            # a test-specific directory
            with override_settings(EMAIL_FILE_PATH=email_dir):
                resp = self.post('aelo_run', params)
                if resp.status_code == 400:
                    self.assertIsNotNone(failure_reason)
                    content = json.loads(resp.content)
                    self.assertIn(failure_reason, content['error_msg'])
                    return
                self.assertEqual(resp.status_code, 200)
                # the job is supposed to start
                # and, if failure_reason is not None, to fail afterwards
                try:
                    js = json.loads(resp.content.decode('utf8'))
                except Exception:
                    raise ValueError(
                        b'Invalid JSON response: %r' % resp.content)
                job_id = js['job_id']
                self.wait()
                if failure_reason:
                    tb = self.get('%s/traceback' % job_id)
                    if not tb:
                        sys.stderr.write('Empty traceback, please check!\n')
                    self.assertIn(failure_reason, '\n'.join(tb))
                else:
                    results = self.get('%s/results' % job_id)
                    self.assertGreater(
                        len(results), 0, 'The job produced no outputs!')
                # # FIXME: we should use the overridden EMAIL_FILE_PATH,
                # #        so email_dir would contain only one file
                # email_file = os.listdir(email_dir)[0]
                app_msgs_dir = os.path.join(
                    config.directory.custom_tmp or tempfile.gettempdir(),
                    'app-messages')
                email_files = glob.glob(os.path.join(app_msgs_dir, '*'))
                email_file = max(email_files, key=os.path.getctime)
                with open(os.path.join(email_dir, email_file), 'r') as f:
                    email_content = f.read()
                    print(email_content)
                if failure_reason:
                    self.assertIn('failed', email_content)
                else:
                    self.assertIn('finished correctly', email_content)
                email_from = settings.EMAIL_HOST_USER
                email_to = settings.EMAIL_SUPPORT
                asce_version = params.get(
                    'asce_version', OqParam.asce_version.default)
                self.assertIn(f'From: {email_from}', email_content)
                self.assertIn('To: django-test-user@email.test', email_content)
                self.assertIn(f'Reply-To: {email_to}', email_content)
                self.assertIn(
                    f"Site name: {params['site_name']}\n"
                    f"Latitude: {params['lat']}, Longitude: {params['lon']}\n"
                    f"Site Class: Vs30 = {params['vs30']} m/s\n"
                    f"ASCE standard: {ASCE_VERSIONS[asce_version]}\n"
                    f"AELO version: {get_aelo_version()}\n\n", email_content)
                if failure_reason:
                    self.assertIn(failure_reason, email_content)
                else:
                    self.assertIn('Please find the results here:',
                                  email_content)
                    self.assertIn(f'engine/{job_id}/outputs', email_content)
        # Check that the Django views to visualize simplified and advanced outputs
        # pages do not raise any exceptions
        self.c.get(f'/engine/{job_id}/outputs')
        self.c.get(f'/engine/{job_id}/outputs_aelo')
        self.c.get(f'/v1/calc/{job_id}/download_png/hcurves.png')
        self.c.get(f'/v1/calc/{job_id}/download_png/site.png')
        self.c.get(f'/v1/calc/{job_id}/download_png/mce.png')
        self.c.get(f'/v1/calc/{job_id}/download_png/disagg_by_src-All-IMTs.png')
        ret = self.post('%s/remove' % job_id)
        if ret.status_code != 200:
            raise RuntimeError('Unable to remove job %s:\n%s' % (job_id, ret))

    def get_tested_lon_lat(self, model):
        test_sites_csv = 'openquake/qa_tests_data/mosaic/test_sites.csv'
        with open(test_sites_csv, 'r') as csv_file:
            csv_reader = csv.DictReader(csv_file)
            for row in csv_reader:
                if row['model'] == model:
                    break
            else:
                raise ValueError(f'No tested site was found for {model}')
            return float(row['lon']), float(row['lat'])

    def test_aelo_successful_run_CCA_then_remove_calc(self):
        lon, lat = self.get_tested_lon_lat('CCA')
        # NOTE: the site_name is transformed into a description and a custom_site_id
        params = dict(
            lon=lon, lat=lat, vs30='800.0', site_name='CCA SITE')
        self.aelo_run_then_remove(params)

    # NOTE: we can easily add tests for other models as follows:

    # def test_aelo_successful_run_EUR(self):
    #     lon, lat = self.get_tested_lon_lat('EUR')
    #     params = dict(
    #         lon=lon, lat=lat, vs30='800.0', site_name='EUR_SITE')
    #     self.aelo_run_then_remove(params)

    # def test_aelo_successful_run_JPN(self):
    #     lon, lat = self.get_tested_lon_lat('JPN')
    #     params = dict(
    #         lon=lon, lat=lat, vs30='800.0', site_name='JPN_SITE')
    #     self.aelo_run_then_remove(params)

    def test_aelo_failing_run_mosaic_model_not_found(self):
        params = dict(
            lon='-86.0', lat='88.0', vs30='800.0', site_name='SOMEWHERE')
        failure_reason = (
            f"Site at lon={params['lon']} lat={params['lat']}"
            f" is not covered by any model!")
        self.aelo_run_then_remove(params, failure_reason)

    def aelo_invalid_input(self, params, expected_error):
        # NOTE: avoiding to print the expected traceback
        logging.disable(logging.CRITICAL)
        resp = self.post('aelo_run', params)
        logging.disable(logging.NOTSET)
        self.assertEqual(resp.status_code, 400)
        resp_dict = json.loads(resp.content.decode('utf8'))
        print(resp_dict)
        self.assertIn(expected_error, resp_dict['error_msg'])

    def test_aelo_invalid_latitude(self):
        params = dict(lon='-86', lat='100', vs30='800', site_name='CCA_SITE')
        self.aelo_invalid_input(params, 'latitude 100.0 > 90')

    def test_aelo_invalid_longitude(self):
        params = dict(lon='-186', lat='12', vs30='800', site_name='CCA_SITE')
        self.aelo_invalid_input(params, 'longitude -186.0 < -180')

    def test_aelo_invalid_vs30(self):
        params = dict(lon='-86', lat='12', vs30='-800', site_name='CCA_SITE')
        self.aelo_invalid_input(params, 'vs30 -800.0 is smaller than the minimum (150)')
        params = dict(lon='-86', lat='12', vs30='4000', site_name='CCA_SITE')
        self.aelo_invalid_input(params, 'vs30 4000.0 is bigger than the maximum (1525)')

    def test_aelo_invalid_site_name(self):
        site_name = 'a' * (settings.MAX_AELO_SITE_NAME_LEN + 1)
        params = dict(lon='-86', lat='12', vs30='800', site_name=site_name)
        self.aelo_invalid_input(
            params,
            "site name can not be longer than %s characters" %
            settings.MAX_AELO_SITE_NAME_LEN)

    def test_aelo_can_not_run_normal_calc(self):
        with open(os.path.join(self.datadir, 'archive_ok.zip'), 'rb') as a:
            resp = self.post('run', dict(archive=a))
        assert resp.status_code == 404, resp

    def test_aelo_can_not_validate_zip(self):
        with open(os.path.join(self.datadir, 'archive_err_1.zip'), 'rb') as a:
            resp = self.post('validate_zip', dict(archive=a))
        assert resp.status_code == 404, resp

    def test_announcement(self):
        # NOTE: this test might be moved to the currently missing
        #       test_restricted_mode.py. Anyway, both the AELO and the
        #       RESTRICTED modes imply LOCKDOWN=True and add the announcements
        #       app to the INSTALLED_APPS.
        announcement_model = apps.get_model(app_label='announcements',
                                            model_name='Announcement')
        announcement = announcement_model(
            title='TEST TITLE', content='Test content', show=False)
        announcement.save()
        announcement.delete()

    def test_displayed_values(self):
        test_vals_in = [
            0.0000, 0.30164, 1.10043, 0.00101, 0.00113, 0.00115,
            0.0101, 0.0109, 0.0110, 0.1234, 0.126, 0.109, 0.101,
            0.991, 0.999, 1.001, 1.011, 1.101, 1.1009, 1.5000]
        expected = [
            '0.0', '0.30', '1.10', '0.0010', '0.0011', '0.0012', '0.010',
            '0.011', '0.011', '0.12', '0.13', '0.11', '0.10', '0.99',
            '1.00', '1.00', '1.01', '1.10', '1.10', '1.50']
        computed = [get_disp_val(v) for v in test_vals_in]
        assert expected == computed

    def test_aelo_changelog(self):
        resp = self.c.get('/engine/aelo_changelog')
        self.assertEqual(resp.status_code, 200)

    def test_aelo_site_classes(self):
        resp = self.c.get('/v1/aelo_site_classes')
        resp = json.loads(resp.content.decode('utf8'))
        self.assertEqual(resp['ASCE7-22']['default'],
                         {'display_name': 'Default', 'vs30': [260, 365, 530]})
        self.assertEqual(resp['ASCE7-22']['BC'],
                         {'display_name': 'BC - Soft rock', 'vs30': 760})
        self.assertEqual(resp['ASCE7-16']['BC'],
                         {'display_name': 'B-C boundary', 'vs30': 760})
