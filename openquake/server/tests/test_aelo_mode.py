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


# NB: run these tests with OQ_APPLICATION_MODE=AELO,
import os
import sys
import json
import tempfile
import string
import unittest
import secrets
import csv
import logging
import pytest

import django
from django.apps import apps
from django.contrib.auth import get_user_model
from django.conf import settings
from django.test import RequestFactory, override_settings
from django.urls import Resolver404, resolve
from openquake.calculators.base import get_aelo_version
from openquake.commonlib.oqvalidation import OqParam, ASCE_VERSIONS
from openquake.commonlib.logs import dbcmd
from openquake.server import views
from openquake.server.tests.views_test import (
    EngineServerTestCase, get_or_create_user,
    start_webui, stop_webui)
from openquake.server.views import (
    get_disp_val, drop_email_file_path)

django.setup()
try:
    User = get_user_model()
except RuntimeError:
    raise unittest.SkipTest('Use pytest-django to run such tests') from None


@pytest.mark.parametrize('path', [
    '/v1/calc/list_tags', '/v1/calc/create_tag/test',
    '/v1/calc/delete_tag/test', '/v1/calc/1/add_tag/test',
    '/v1/calc/1/remove_tag/test',
    '/v1/calc/1/set_preferred_job_for_tag/test',
    '/v1/calc/unset_preferred_job_for_tag/test',
    '/v1/calc/get_preferred_job_for_tag/test', '/tagadmin/'])
def test_aelo_tag_routes_unavailable(path):
    with pytest.raises(Resolver404):
        resolve(path)


class EngineServerAeloModeTestCase(EngineServerTestCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        dbcmd('reset_is_running')  # cleanup stuck calculations
        cls.job_ids = []
        env = os.environ.copy()
        env['OQ_DISTRIBUTE'] = 'no'
        username = 'django-test-user'
        password = ''.join((secrets.choice(
            string.ascii_letters + string.digits + string.punctuation)
            for i in range(8)))
        cls.username = username
        cls.password = password
        (cls.webserver, cls.webserver_thread,
         cls.c) = start_webui()

    def setUp(self):
        self.user, created = User.objects.get_or_create(
            username=self.username, email='django-test-user@email.test')
        if created:
            self.user.set_password(self.password)
            self.user.save()
        self.user.profile.level = 1
        self.user.profile.save()
        self.c.session.cookies.clear()
        self.c.login(username=self.username, password=self.password)

    @classmethod
    def tearDownClass(cls):
        cleanup_user, created = User.objects.get_or_create(
            username=cls.username, email='django-test-user@email.test')
        if created:
            cleanup_user.set_password(cls.password)
            cleanup_user.save()
        cls.c.session.cookies.clear()
        cls.c.login(username=cls.username, password=cls.password)
        try:
            cls.wait()
        finally:
            stop_webui(cls.webserver, cls.webserver_thread)
            cleanup_user.delete()
        super().tearDownClass()

    def tearDown(self):
        self.user.delete()
        super().tearDown()

    def aelo_run_then_remove(self, params, failure_reason=None):
        # NOTE: We make Django filebased.EmailBackend write each email
        # notification into a separate directory, so afterwards we can
        # retrieve a single file from it, corresponding to the tested job
        with tempfile.TemporaryDirectory() as email_dir:
            # NOTE: we can't use Django override_settings to override
            #       EMAIL_FILE_PATH, because it would work only in the
            #       current process (subprocess would use the original
            #       settings). Instead, we explicitly propagate the
            #       directory to the child process.
            params['email_file_path'] = email_dir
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
                    b'Invalid JSON response: %r' % resp.content) from None
            job_id = js['job_id']
            self.wait()
            if failure_reason:
                tb = self.get('%s/traceback' % job_id)
                if not tb:
                    sys.stderr.write('Empty traceback, please check!\n')
                self.assertIn(failure_reason, '\n'.join(tb))
            else:
                results = self.get('%s/results' % job_id)
                self.assertTrue(results, 'The job produced no outputs!')
            email_files = os.listdir(email_dir)
            self.assertEqual(
                len(email_files), 1,
                f'Expected exactly one email, found {len(email_files)}'
                f' in {email_dir}: {email_files}')
            with open(os.path.join(email_dir, email_files[0]), 'r') as f:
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
                self.assertIn('Please find the results here:', email_content)
                self.assertIn(f'engine/{job_id}/outputs', email_content)
        # Check that the Django views to visualize simplified and advanced
        # outputs pages do not raise any exceptions
        self.c.get(f'/engine/{job_id}/outputs')
        self.c.get(f'/engine/{job_id}/outputs_aelo')
        self.c.get(f'/v1/calc/{job_id}/download_png/hcurves.png')
        self.c.get(f'/v1/calc/{job_id}/download_png/site.png')
        self.c.get(f'/v1/calc/{job_id}/download_png/mce.png')
        self.c.get(
            f'/v1/calc/{job_id}/download_png/disagg_by_src-All-IMTs.png')
        if not failure_reason:
            self.check_shared_outputs(job_id)
        ret = self.post('%s/remove' % job_id)
        if ret.status_code != 200:
            raise RuntimeError('Unable to remove job %s:\n%s' % (job_id, ret))

    def check_shared_outputs(self, job_id):
        # Exercise sharing with the real job, datastore and a level 0 user.
        viewer, password = get_or_create_user(0)
        results_url = f'/v1/calc/{job_id}/results'
        plot_url = f'/v1/calc/{job_id}/download_png/hcurves.png'
        try:
            self.c.session.cookies.clear()
            self.assertTrue(self.c.login(
                username=viewer.username, password=password))
            self.assertEqual(self.c.get(results_url).status_code, 403)
            self.assertEqual(self.c.get(plot_url).status_code, 403)
            self.assertEqual(self.post(f'{job_id}/share').status_code, 403)
            self.c.session.cookies.clear()
            self.assertTrue(self.c.login(
                username=self.username, password=self.password))
            self.assertEqual(self.post(f'{job_id}/share').status_code, 200)
            self.c.session.cookies.clear()
            self.assertTrue(self.c.login(
                username=viewer.username, password=password))
            response = self.c.get(results_url)
            self.assertEqual(response.status_code, 200)
            self.assertIn('hcurves', [r['type'] for r in response.json()])
            for suffix in ('outputs', 'outputs_aelo'):
                response = self.c.get(f'/engine/{job_id}/{suffix}')
                self.assertEqual(response.status_code, 200)
                self.assertIn(b'CCA SITE', response.content)
            response = self.c.get(plot_url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers['Content-Type'], 'image/png')
            self.assertTrue(response.content.startswith(b'\x89PNG\r\n\x1a\n'))
            self.c.session.cookies.clear()
            self.assertTrue(self.c.login(
                username=self.username, password=self.password))
            self.assertEqual(self.post(f'{job_id}/unshare').status_code, 200)
            self.c.session.cookies.clear()
            self.assertTrue(self.c.login(
                username=viewer.username, password=password))
            self.assertEqual(self.c.get(results_url).status_code, 403)
            self.assertEqual(self.c.get(plot_url).status_code, 403)
        finally:
            self.c.session.cookies.clear()
            self.c.login(username=self.username, password=self.password)
            viewer.delete()

    def test_aelo_run_without_authentication(self):
        # Without authentication, submission reaches actual input validation.
        request = RequestFactory().post('/v1/calc/aelo_run', dict(
            lon='9', lat='100', vs30='760', site_name='Invalid latitude'),
            HTTP_HOST='testserver')
        with override_settings(LOCKDOWN=False):
            response = views.aelo_run(request)
        self.assertEqual(response.status_code, 400)
        self.assertIn('latitude 100.0 > 90',
                      json.loads(response.content)['error_msg'])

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

    def test_email_file_path_is_ignored_outside_tests(self):
        # outside the tests a client cannot choose where the notification
        # emails are written
        data = {'email_file_path': '/tmp/somewhere', 'lon': '1'}
        with override_settings(TEST=False):
            self.assertEqual(drop_email_file_path(dict(data)), {'lon': '1'})
        with override_settings(TEST=True):
            self.assertEqual(drop_email_file_path(dict(data)), data)

    def test_aelo_successful_run_CCA_then_remove_calc(self):
        self.user.profile.level = 2
        self.user.profile.save()
        lon, lat = self.get_tested_lon_lat('CCA')
        # NOTE: site_name is transformed into description and custom_site_id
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
        failure_reason = 'File not found'
        # searching for non-ecisting PAR/in/job_vs30.ini since the point
        # is far from mosaic.gpkg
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
        return resp_dict

    def test_aelo_invalid_latitude(self):
        params = dict(lon='-86', lat='100', vs30='800', site_name='CCA_SITE')
        self.aelo_invalid_input(params, 'latitude 100.0 > 90')

    def test_aelo_invalid_longitude(self):
        params = dict(lon='-186', lat='12', vs30='800', site_name='CCA_SITE')
        self.aelo_invalid_input(params, 'longitude -186.0 < -180')

    def test_aelo_invalid_vs30(self):
        params = dict(lon='-86', lat='12', vs30='-800', site_name='CCA_SITE')
        self.aelo_invalid_input(
            params, 'vs30 -800.0 is smaller than the minimum (150)')
        params = dict(lon='-86', lat='12', vs30='4000', site_name='CCA_SITE')
        self.aelo_invalid_input(
            params, 'vs30 4000.0 is bigger than the maximum (1525)')

    def test_aelo_invalid_site_class(self):
        params = dict(lon='-86', lat='12', vs30='760', site_name='CCA_SITE',
                      asce_version='ASCE7-22', site_class='unknown')
        data = self.aelo_invalid_input(params, 'unknown')
        self.assertEqual(data['invalid_inputs'], ['site_class'])

    def test_aelo_non_numeric_vs30_with_site_class(self):
        params = dict(lon='-86', lat='12', vs30='not-a-number',
                      site_name='CCA_SITE', asce_version='ASCE7-22',
                      site_class='BC')
        data = self.aelo_invalid_input(params, 'not-a-number')
        self.assertEqual(data['invalid_inputs'], ['vs30'])

    def test_aelo_site_class_unsupported_by_asce_version(self):
        params = dict(lon='-86', lat='12', vs30='530', site_name='CCA_SITE',
                      asce_version='ASCE7-16', site_class='C')
        data = self.aelo_invalid_input(
            params, 'C is not a site class of ASCE7-16')
        self.assertEqual(data['invalid_inputs'], ['site_class'])

    def test_aelo_invalid_asce_version_with_site_class(self):
        params = dict(lon='-86', lat='12', vs30='760', site_name='CCA_SITE',
                      asce_version='unknown', site_class='BC')
        data = self.aelo_invalid_input(params, 'unknown')
        self.assertEqual(data['invalid_inputs'], ['asce_version'])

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
