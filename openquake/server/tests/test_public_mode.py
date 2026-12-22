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

# NB: run these tests with OQ_APPLICATION_MODE unset (empty),
import io
import os
import re
import sys
import json
import pprint
import numpy
import gzip
import logging
import zipfile
import django
from django.test import LiveServerTestCase, override_settings
from threading import Event
from openquake.baselib import config
from openquake.commonlib.logs import dbcmd
from openquake.engine.export import core
from openquake.commonlib.db import actions
from openquake.commonlib.dbapi import db
from openquake.server.views import job_complete_callback_state
from openquake.server.tests.views_test import (
    EngineServerTestCase, loadnpz, start_webui, stop_webui)
from openquake.qa_tests_data.classical import case_01

django.setup()


class EngineServerPublicModeTestCase(EngineServerTestCase):
    """
    Here there are some real functional tests starting an engine server and
    running computations.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        dbcmd('reset_is_running')  # cleanup stuck calculations
        cls.job_ids = []
        cls.webserver, cls.webserver_thread, cls.c = start_webui()

    @classmethod
    def tearDownClass(cls):
        cls.wait()
        stop_webui(cls.webserver, cls.webserver_thread)
        super().tearDownClass()

    def postzip(self, archive):
        with open(os.path.join(self.datadir, archive), 'rb') as a:
            resp = self.post('run', dict(archive=a))
        try:
            js = json.loads(resp.content.decode('utf8'))
        except Exception:
            raise ValueError(
                b'Invalid JSON response: %r' % resp.content) from None
        if resp.status_code == 200:  # ok case
            return dict(job_id=js['job_id'])
        else:  # error case
            return dict(tb_str='\n'.join(js['traceback']), job_id=js['job_id'])

    def test_authentication_status(self):
        response = self.c.get('/v1/authentication/status')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'authentication_required': False})

    def test_calc_list_malformed_filters(self):
        # malformed filters give HTTP 400, not 500
        for params in [dict(limit='abc'), dict(offset='x'),
                       dict(is_running='maybe'), dict(preferred_only='y')]:
            for path in ['/v1/calc/list', '/v1/calc/list/count']:
                resp = self.c.get(path, params)
                self.assertEqual(resp.status_code, 400, (path, params))
        # limit=-1 means no limit
        resp = self.c.get('/v1/calc/list', dict(limit='-1'))
        self.assertEqual(resp.status_code, 200)

    def test_404(self):
        # looking for a missing calc_id
        resp = self.c.get('/v1/calc/0')
        assert resp.status_code == 404, resp

    def test_ok(self):
        job_id = self.postzip('archive_ok.zip')['job_id']
        self.wait()
        log = self.get('%s/log/:' % job_id)
        if config.distribution.log_level == 'error':
            self.assertEqual(len(log), 0)
        else:
            self.assertGreater(len(log), 0)
        results = self.get('%s/results' % job_id)
        self.assertGreater(len(results), 0)
        # check that a hidden output is visible and downloadable in PUBLIC mode
        self.assertIn('exposure', [res['type'] for res in results])
        for res in results:
            for etype in res['outtypes']:  # test all export types
                text = self.get_text(
                    'result/%s' % res['id'], export_type=etype)
                print('downloading result/%s' % res['id'], res['type'], etype)
                self.assertGreater(len(text), 0)

        # test no filtering in actions.get_calcs
        all_jobs = self.get('list')
        self.assertGreater(len(all_jobs), 0)

        # make it call db.actions.get_calcs with most parameters, to make sure it does
        # not raise exceptions when making the query
        list_url = ('list?user_name_like=%test%&is_running=1'
                    '&calculation_mode=event_based'
                    '&order_by=description&order_dir=ASC'
                    '&limit=1&offset=1&include_shared=1'
                    '&start_time=2022-01-01')
        self.assertIsInstance(self.get(list_url), list)

        extract_url = '/v1/calc/%s/extract/' % job_id

        # check eids_by_gsim
        resp = self.c.get(extract_url + 'eids_by_gsim')
        dic = dict(loadnpz([resp.content]))
        for gsim, eids in dic.items():
            numpy.testing.assert_equal(eids, numpy.sort(eids)), gsim
        self.assertEqual(len(dic['[AtkinsonBoore2003SInter]']), 33)

        # check extract/composite_risk_model.attrs
        url = extract_url + 'composite_risk_model.attrs'
        self.assertEqual(self.c.get(url).status_code, 200)

        # check asset_tags
        resp = self.c.get(extract_url + 'asset_tags')
        got = loadnpz([resp.content])
        self.assertEqual(len(got['taxonomy']), 7)

        # check exposure_metadata
        resp = self.c.get(extract_url + 'exposure_metadata')
        got = loadnpz([resp.content])['json']
        dic = json.loads(bytes(got))
        self.assertEqual(sorted(dic['tagnames']), ['taxonomy'])
        self.assertEqual(sorted(dic['names']),
                         ['value-number', 'value-structural'])

        # check assets
        resp = self.c.get(
            extract_url + 'assets?taxonomy=MC-RLSB-2&taxonomy=W-SLFB-1')
        if resp.status_code == 500:  # should never happen
            raise RuntimeError(resp.content.decode('utf8'))
        got = loadnpz([resp.content])
        self.assertEqual(len(got['array']), 25)

        # check losses_by_asset
        resp = self.c.get(extract_url + 'losses_by_asset')
        if resp.status_code == 500:  # should never happen
            raise RuntimeError(resp.content.decode('utf8'))
        got = loadnpz([resp.content])
        self.assertEqual(len(got['rlz-000']), 95)

        # check agg_losses
        resp = self.c.get(
            extract_url + 'agg_losses/structural?taxonomy=W-SLFB-1')
        got = loadnpz([resp.content])
        self.assertEqual(len(got['array']), 1)  # expected 1 aggregate value
        self.assertEqual(resp.status_code, 200)

        # check *-aggregation
        resp = self.c.get(
            extract_url + 'agg_losses/structural?taxonomy=*')
        got = loadnpz([resp.content])
        self.assertEqual(len(got['tags']), 6)  # expected 6 taxonomies
        self.assertEqual(len(got['array']), 6)  # expected 6 aggregates
        self.assertEqual(resp.status_code, 200)

        # there is some logic in `core.export_from_db` that it is only
        # exercised when the export fails
        datadir, _dskeys = actions.get_results(db, job_id)
        # try to export a non-existing output
        with self.assertRaises(core.DataStoreExportError) as ctx:
            core.export_from_db(('XXX', 'csv'), job_id, datadir, '/tmp')
        self.assertIn('Could not export XXX in csv', str(ctx.exception))

        # check MFD distribution
        extract_url = '/v1/calc/%s/extract/event_based_mfd?' % job_id
        got = loadnpz([self.c.get(extract_url).content])
        self.assertGreater(len(got['mag']), 1)
        self.assertGreater(len(got['freq']), 1)

        # check rupture_info
        extract_url = '/v1/calc/%s/extract/rupture_info' % job_id
        got = loadnpz([self.c.get(extract_url).content])
        boundaries = gzip.decompress(bytes(got['boundaries'])).split(b'\n')
        self.assertEqual(len(boundaries), 31)
        for b in boundaries:
            self.assertEqual(b[:12], b'POLYGON((-77')
        # check gmf_data with no data
        extract_url = '/v1/calc/%s/extract/gmf_data?event_id=28' % job_id
        got = loadnpz([self.c.get(extract_url).content])
        self.assertEqual(len(got['rlz-000']), 3)

        # check extract_sources
        extract_url = '/v1/calc/%s/extract/sources?' % job_id
        got = loadnpz([self.c.get(extract_url).content])
        self.assertEqual(list(got), ['src_gz', 'extra', 'array'])
        self.assertGreater(len(got['array']), 0)

        # cleanup
        self.post('%s/remove' % job_id)

    def test_classical(self):
        job_id = self.postzip('classical.zip')['job_id']
        self.wait()
        # check that we get at least the following 4 outputs
        # fullreport, hcurves, hmaps, realizations
        # we can add more outputs in the future
        results = self.get('%s/results' % job_id)
        resnames = [res['name'] for res in results]
        self.assertEqual(resnames, ['Full Report', 'Hazard Curves',
                                    'Hazard Maps', 'Hazard Maps Statistics',
                                    'Realizations'])

        # check the filename of the hmaps
        hmaps_id = results[2]['id']
        resp = self.c.head('/v1/calc/result/%s?export_type=csv' % hmaps_id)
        #
        # remove output ID digits from the filename
        cd = re.sub(r'\d', '', resp.headers['Content-Disposition'])
        self.assertEqual(
            cd, 'attachment; filename=output--hazard_map-mean_.csv')

        # check oqparam
        dic = self.get('%s/extract/oqparam' % job_id)  # parameters
        self.assertEqual(dic['calculation_mode'], 'classical')

        # check extract hcurves
        url = '/v1/calc/%s/extract/hcurves?kind=stats&imt=PGA' % job_id
        resp = self.c.get(url)
        self.assertEqual(resp.status_code, 200)

        # check deleting job without the webAPI
        dbcmd('del_calc', job_id, 'django-test-user')

    def test_abort(self):
        resp = self.c.post('/v1/calc/0/abort')  # 0 is a non-existing job
        # before, the answer was 200 with an error message
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.json(), {'error': 'Unknown job 0'})

    def test_err_1(self):
        # NOTE: avoiding to print the expected traceback
        logging.disable(logging.CRITICAL)
        # the rupture XML file has a syntax error
        job_id = self.postzip('archive_err_1.zip')['job_id']
        self.wait()
        logging.disable(logging.NOTSET)

        tb = self.get('%s/traceback' % job_id)
        if not tb:
            sys.stderr.write('Empty traceback, please check!\n')

        self.post('%s/remove' % job_id)
        # make sure job_id is no more in the list of jobs
        job_ids = [job['id'] for job in self.get('list')]
        self.assertFalse(job_id in job_ids)

    def test_err_2(self):
        # NOTE: avoiding to print the expected traceback
        logging.disable(logging.CRITICAL)
        # the file logic-tree-source-model.xml is missing
        resp = self.postzip('archive_err_2.zip')
        logging.disable(logging.NOTSET)
        self.assertIn('No such file', resp['tb_str'])
        self.post('%s/remove' % resp['job_id'])

    def test_err_3(self):
        # NOTE: avoiding to print the expected traceback
        logging.disable(logging.CRITICAL)
        # there is no file job.ini, job_hazard.ini or job_risk.ini
        resp = self.postzip('archive_err_3.zip')
        logging.disable(logging.NOTSET)
        self.assertIn('There are no .ini files in the archive', resp['tb_str'])
        self.post('%s/remove' % resp['job_id'])

    def archive_with_path_outside(self):
        # an archive whose job.ini refers to a file which is not in it
        dirname = os.path.dirname(case_01.__file__)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as z:
            for name in ('source_model.xml', 'source_model_logic_tree.xml',
                         'gsim_logic_tree.xml'):
                z.write(os.path.join(dirname, name), name)
            with open(os.path.join(dirname, 'job.ini')) as f:
                ini = f.read()
            z.writestr('job.ini', ini + '\n[extra]\n'
                       'site_model_file = ../site_model.csv\n')
        buf.seek(0)
        buf.name = 'archive.zip'
        return buf

    def test_run_path_outside_the_archive(self):
        logging.disable(logging.CRITICAL)
        resp = self.post('run', dict(archive=self.archive_with_path_outside()))
        logging.disable(logging.NOTSET)
        self.assertEqual(resp.status_code, 500)
        js = resp.json()
        self.assertIn('must be among the uploaded files',
                      '\n'.join(js['traceback']))
        self.post('%s/remove' % js['job_id'])

    def test_validate_path_outside_the_archive(self):
        resp = self.post('validate_zip',
                         dict(archive=self.archive_with_path_outside()))
        self.assertEqual(resp.status_code, 200)
        dic = resp.json()
        self.assertFalse(dic['valid'])
        self.assertIn('must be among the uploaded files', dic['error_msg'])

    def test_run_ini(self):
        job_ini = os.path.join(os.path.dirname(case_01.__file__), 'job.ini')
        resp = self.post('run_ini', dict(job_ini=job_ini))
        self.assertEqual(resp.status_code, 200)

    def test_available_gsims(self):
        resp = self.c.get('/v1/available_gsims')
        self.assertIn(b'ChiouYoungs2014PEER', resp.content)

    def test_ini_defaults(self):
        resp = self.c.get('/v1/ini_defaults')
        self.assertEqual(resp.status_code, 200)
        # make sure an old name still works
        dic = resp.json()
        assert 'reference_depth_to_1pt0km_per_sec' not in dic
        self.assertIn(b'asset_hazard_distance', resp.content)

    def test_validate_zip(self):
        with open(os.path.join(self.datadir, 'archive_err_1.zip'), 'rb') as a:
            resp = self.post('validate_zip', dict(archive=a))
        dic = json.loads(resp.content.decode('utf8'))
        # error Could not convert insuranceLimit->positivefloat
        pprint.pprint(dic)
        if dic['error_msg'] is None:  # this should not happen
            raise django.test.SkipTest(dic)

    def test_validate_ini(self):
        job_ini = os.path.join(os.path.dirname(case_01.__file__), 'job.ini')
        resp = self.post('validate_ini', dict(job_ini=job_ini))
        assert resp.status_code == 200, resp
        dic = json.loads(resp.content.decode('utf8'))
        pprint.pprint(dic)

    def test_can_not_run_aelo_calc(self):
        params = dict(
            lon=10, lat=45, vs30='800.0', siteid='SITE')
        resp = self.post('aelo_run', params)
        assert resp.status_code == 404, resp

    # tests for nrml validation

    def test_validate_nrml_valid(self):
        valid_file = os.path.join(self.datadir, 'vulnerability_model.xml')
        with open(valid_file) as vf:
            valid_content = vf.read()
        resp = self.post_nrml(valid_content)
        self.assertEqual(resp.status_code, 200)
        resp_text_dict = json.loads(resp.content.decode('utf8'))
        self.assertTrue(resp_text_dict['valid'])
        self.assertIsNone(resp_text_dict['error_msg'])
        self.assertIsNone(resp_text_dict['error_line'])

    def test_validate_nrml_invalid(self):
        invalid_file = os.path.join(self.datadir,
                                    'vulnerability_model_invalid.xml')
        with open(invalid_file) as vf:
            invalid_content = vf.read()
        resp = self.post_nrml(invalid_content)
        self.assertEqual(resp.status_code, 200)
        resp_text_dict = json.loads(resp.content.decode('utf8'))
        self.assertFalse(resp_text_dict['valid'])
        self.assertIn(u'Could not convert lossRatio->positivefloats:'
                      ' float -0.018800826 < 0',
                      resp_text_dict['error_msg'])
        self.assertEqual(resp_text_dict['error_line'], 7)

    def test_validate_nrml_unclosed_tag(self):
        invalid_file = os.path.join(self.datadir,
                                    'vulnerability_model_unclosed_tag.xml')
        with open(invalid_file) as vf:
            invalid_content = vf.read()
        resp = self.post_nrml(invalid_content)
        self.assertEqual(resp.status_code, 200)
        resp_text_dict = json.loads(resp.content.decode('utf8'))
        self.assertFalse(resp_text_dict['valid'])
        self.assertIn(u'mismatched tag', resp_text_dict['error_msg'])
        self.assertEqual(resp_text_dict['error_line'], 9)

    def test_validate_nrml_missing_parameter(self):
        # passing a wrong parameter, instead of the required 'xml_text'
        resp = self.c.post('/v1/valid/', foo='bar')
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.content,
                         b'Please provide the "xml_text" parameter')


@override_settings(ROOT_URLCONF='openquake.server.tests.test_urls')
class CallbackTest(LiveServerTestCase):
    """
    Integration test checking the callback on job completion
    """

    def setUp(self):
        (self.webserver, self.webserver_thread,
         self.client) = start_webui()
        self.on_job_complete_event = Event()
        self.on_job_complete_data = {}
        job_complete_callback_state['event'] = self.on_job_complete_event
        job_complete_callback_state['data'] = self.on_job_complete_data

    def test_callback_on_job_successfully_completed(self):
        notify_to = (f"{self.live_server_url}/test/check_callback?"
                     "first=one&second=two")
        job_ini = os.path.join(os.path.dirname(case_01.__file__), 'job.ini')
        post_args = dict(
            job_ini=job_ini,
            notify_to=notify_to,
            job_owner='custom_owner',
        )
        resp = self.client.post('/v1/calc/run_ini', post_args)
        self.assertEqual(resp.status_code, 200)
        job_info = json.loads(resp.content.decode('utf8'))
        self.assertEqual(job_info['user_name'], 'custom_owner')
        job_id = job_info['job_id']
        self.on_job_complete_event.wait(timeout=30)
        self.assertTrue(self.on_job_complete_event.is_set(),
                        "Expected on_job_complete_event to be set, "
                        "but it was not.")
        body = self.on_job_complete_data['body']
        get_params = self.on_job_complete_data['GET']
        self.assertEqual(body['job_id'], job_id)
        self.assertEqual(body['status'], 'complete')
        self.assertEqual(body['user_name'], 'custom_owner')
        self.assertEqual(get_params['first'], 'one')
        self.assertEqual(get_params['second'], 'two')

    def tearDown(self):
        stop_webui(self.webserver, self.webserver_thread)
        super().tearDown()

    # TODO: we could add a test to test the callback in case of a job that starts
    # successfully (the inputs are valid) but fails afterwards.
