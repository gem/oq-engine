# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2026 GEM Foundation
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

# NB: run these tests with OQ_APPLICATION_MODE=RESTRICTED,
import json
import re
from urllib.parse import urljoin

import h5py
import pytest
from openquake.commonlib.logs import dbcmd
from openquake.server.tests.pages.engine_page import EnginePage
from openquake.server.tests.pages.login_page import LoginPage
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import expect


@pytest.mark.parametrize("user", [0], indirect=True)
@pytest.mark.parametrize("application_mode", ["RESTRICTED"], indirect=True)
def test_login(ui_logged_in_page, user, test_credentials):
    expect(ui_logged_in_page.get_by_text(
        f"Hello, {test_credentials['username']}")).to_be_visible()
    ui_logged_in_page.wait_for_load_state("networkidle")


@pytest.mark.parametrize("user", [0], indirect=True)
@pytest.mark.parametrize("application_mode", ["RESTRICTED"], indirect=True)
def test_login_logout(page, live_server, user, test_credentials,
                      application_mode):
    # log in and out by clicking on the buttons of the web interface
    LoginPage(page, live_server.url).check_login_and_logout(
        test_credentials['username'], test_credentials['password'])


@pytest.mark.parametrize("user", [0], indirect=True)
@pytest.mark.parametrize("application_mode", ["RESTRICTED"], indirect=True)
def test_login_wrong_password(page, live_server, user, test_credentials,
                              application_mode):
    LoginPage(page, live_server.url).check_wrong_password(
        test_credentials['username'])


# NB: page.route(url_pattern, handler) intercepts the requests of the
# browser matching the pattern, which never reach the server: the handler
# receives each one as a Route object and either answers it at once with
# route.fulfill(...) or keeps it, to answer it later in the test (e.g. to
# check the page while the request is pending).
# The routes added later take precedence over the ones added before.

# regular expressions, since in a glob the ? would not be a literal; the
# first one matches neither /v1/calc/list/count nor /v1/calc/list_tags
LIST_URL = re.compile(r'/v1/calc/list\?')
COUNT_URL = re.compile(r'/v1/calc/list/count\?')
LOG_URL = '**/v1/calc/42/log/*'
STATUS_URL = '**/v1/calc/42/status'

# record in window.sentFormData the fields of each FormData sent by the
# page, with the names of the files instead of their contents
RECORD_FORM_DATA = '''() => {
    window.sentFormData = [];
    const send = XMLHttpRequest.prototype.send;
    XMLHttpRequest.prototype.send = function (body) {
        if (body instanceof FormData) {
            window.sentFormData.push(Array.from(body.entries(),
                ([name, value]) => [
                    name, value instanceof File ? value.name : value]));
        }
        return send.apply(this, arguments);
    };
}'''


def _job(job_id, status='complete', is_running=False):
    # a calculation as returned by /v1/calc/list
    return dict(id=job_id, owner='test_user', calculation_mode='classical',
                status=status, is_running=is_running,
                description='Job %d' % job_id, url='',
                can_manage_sharing=True, parent_id=None, abortable=False,
                size_mb=1.0, start_time='2026-12-04 10:00:00',
                relevant=True, tags=[])


@pytest.fixture
def calc_table(authenticated_page):
    # the calculation list is served by the test, not by the database;
    # the jobs can be changed in place to change the next replies
    page = authenticated_page
    jobs = [_job(42)]
    # answer the list requests with the current jobs, and the count
    # requests with their number
    page.route(LIST_URL, lambda route: route.fulfill(json=jobs))
    page.route(COUNT_URL, lambda route: route.fulfill(json=len(jobs)))
    # reload, so that also the first list comes from the routes; the page
    # keeps polling them every 3 seconds, until a test calls closeTimer()
    page.reload()
    expect(EnginePage(page).get_job_row(42)).to_be_visible()
    return page, jobs


@pytest.fixture
def running_job_log(authenticated_page):
    # the calculation list shows a running job 42, served by the test;
    # its log has one line, then no new lines, so that the page asks for
    # the status of the job, which is kept unanswered in `pending`
    page = authenticated_page
    job = _job(42, status='executing', is_running=True)
    # answer the list requests with the job, and the count requests with 1
    page.route(LIST_URL, lambda route: route.fulfill(json=[job]))
    page.route(COUNT_URL, lambda route: route.fulfill(json=1))
    # record the URLs of the log requests, answering the first one (from
    # line 0) with a line (time, level, process, message) and the next
    # ones with no lines
    log_urls = []
    line = ['2026-12-10T10:00:00', 'INFO', 'MainProcess/1', 'first line']

    def answer_log(route):
        log_urls.append(route.request.url)
        lines = [line] if route.request.url.endswith('/0:') else []
        # NB: with json=[] Playwright would not send the JSON content type
        route.fulfill(content_type='application/json',
                      body=json.dumps(lines))
    page.route(LOG_URL, answer_log)
    pending = []
    page.route(STATUS_URL, lambda route: pending.append(route))
    # reload, so that also the first list comes from the routes, and stop
    # refreshing the list, which is not needed here
    page.reload()
    row = EnginePage(page).get_job_row(42)
    expect(row).to_be_visible()
    page.evaluate('closeTimer()')
    with page.expect_request(STATUS_URL, timeout=10_000):
        row.get_by_role('link', name='Console').click()
    return page, log_urls, pending


@pytest.mark.parametrize('user', [1], indirect=True)
@pytest.mark.parametrize('application_mode', ['RESTRICTED'], indirect=True)
class TestLogPolling:
    # while the log of a running job has no new lines, the page asks for
    # the status of the job; before, it did that with a synchronous
    # request, which froze the page until the reply

    @pytest.mark.parametrize('reply, running', [
        (dict(json={'is_running': True}), True),
        (dict(json={'is_running': False}), False),
        # a failed status request stops the polling and the log is shown
        # as finished, as on master: an error does not prove that the job
        # ended, but changing this is outside the scope of this test
        (dict(status=500, body='Server Error'), False)])
    def test_status_check(self, running_job_log, reply, running):
        page, log_urls, pending = running_job_log
        # the page responds while the status is pending: the Auto Scroll
        # checkbox can be clicked (before, the click timed out)
        auto_scroll = page.locator('#diaerror_scroll_enabled')
        auto_scroll.click(timeout=5_000)
        expect(auto_scroll).not_to_be_checked()
        title = page.locator('#errorDialog .modal-title')
        expect(title).to_contain_text('Log of calculation 42')
        expect(page.locator('#errorDialog .modal-body p')).to_contain_text(
            'first line')
        num_requests = len(log_urls)
        if running:
            # the log is polled again, from the next line
            with page.expect_request(LOG_URL, timeout=5_000) as req:
                pending[0].fulfill(**reply)
            assert req.value.url.endswith('/log/1:')
        else:
            pending[0].fulfill(**reply)
            expect(title).to_have_text('Log of calculation 42 - finished')
            # the Auto Scroll box is hidden only in the branch that does
            # not schedule the next poll
            expect(page.locator('#diaerror_scroll_enabled_box')).to_be_hidden()
            # and indeed no more log requests arrive (the polling delays
            # are 250 ms and 1 s)
            page.wait_for_timeout(1_500)
            assert len(log_urls) == num_requests

    def test_closed_during_status_check(self, running_job_log):
        page, log_urls, pending = running_job_log
        num_requests = len(log_urls)
        # closing the log aborts the pending status request...
        with page.expect_event(
                'requestfailed', lambda req: req.url.endswith('/status'),
                timeout=5_000):
            page.locator('#errorDialog').get_by_role(
                'button', name='Close').click()
        expect(page.locator('#errorDialog')).to_be_hidden()
        # ...and leaves no request pending and no poll scheduled
        assert page.evaluate(
            'calculation_table.logXhr === null && '
            'calculation_table.logTimeout === null')
        try:
            pending[0].fulfill(json={'is_running': True})
        except PlaywrightError:
            pass  # the request was already aborted
        # and indeed no more log requests arrive (the polling delays are
        # 250 ms and 1 s)
        page.wait_for_timeout(1_500)
        assert len(log_urls) == num_requests
        expect(page.locator('#errorDialog')).to_be_hidden()


@pytest.mark.parametrize('user', [1], indirect=True)
@pytest.mark.parametrize('application_mode', ['RESTRICTED'], indirect=True)
class TestCalculationTable:
    # the error dialog must show a message for any failed request: an HTML
    # page (e.g. from a proxy) is replaced by a message with the HTTP
    # status, a short plain text is shown as it is, and the error of a
    # JSON reply is kept (before, only the 403 case replaced the "...")
    @pytest.mark.parametrize('status, content_type, body, message', [
        (500, 'text/html', '<html><body>Server Error</body></html>',
         'Unable to remove calculation 42 (HTTP 500 Internal Server Error)'),
        (502, 'text/plain', 'Bad Gateway', 'Bad Gateway'),
        (403, 'application/json', '{"error": "Permission denied"}',
         'Permission denied')])
    def test_failed_remove(self, calc_table, status, content_type, body,
                           message):
        page, _ = calc_table
        # answer the remove request with the error of the parameters
        page.route('**/v1/calc/42/remove', lambda route: route.fulfill(
            status=status, content_type=content_type, body=body))
        row = EnginePage(page).get_job_row(42)
        row.get_by_role('link', name='Remove').click()
        page.locator('#confirmModal .btn-confirm').click()
        dialog = page.locator('#errorDialog')
        expect(dialog.locator('.modal-title')).to_have_text('Error')
        expect(dialog.locator('.modal-body-pre')).to_have_text(message)

    # the reply to an upload may not be JSON, e.g. the 413 page of a proxy
    # for a too large archive; before, parsing it failed and no dialog
    # was shown at all
    @pytest.mark.parametrize('status, content_type, body, message', [
        (413, 'text/html', '<html><body>Too large</body></html>',
         'Unable to run the calculation (HTTP 413 Payload Too Large)'),
        (500, 'application/json', '{"error": "Invalid job.ini"}',
         'Invalid job.ini')])
    def test_run_error_message(self, calc_table, status, content_type, body,
                               message):
        page, _ = calc_table
        # answer the upload with the error of the parameters
        page.route('**/v1/calc/run', lambda route: route.fulfill(
            status=status, content_type=content_type, body=body))
        # choosing a file triggers the upload, without any button
        page.locator('#hazard_archive').set_input_files(files=[{
            'name': 'job.zip', 'mimeType': 'application/zip',
            'buffer': b'PK'}])
        dialog = page.locator('#errorDialog')
        expect(dialog.locator('.modal-title')).to_have_text(
            'Calculation not accepted')
        expect(dialog.locator('.modal-body-pre')).to_have_text(message)

    def test_run_error_traceback(self, calc_table):
        # a failed calculation replies with the lines of the traceback,
        # as /v1/calc/run does on errors
        page, _ = calc_table
        lines = ['Traceback (most recent call last):', '', 'ValueError: x']
        # answer the upload with a 500 error containing the traceback
        page.route('**/v1/calc/run', lambda route: route.fulfill(
            status=500, json={'traceback': lines, 'job_id': 43}))
        page.locator('#hazard_archive').set_input_files(files=[{
            'name': 'job.zip', 'mimeType': 'application/zip',
            'buffer': b'PK'}])
        dialog = page.locator('#errorDialog')
        expect(dialog.locator('.modal-title')).to_have_text(
            'Calculation not accepted: traceback')
        # one paragraph for each non-empty line
        expect(dialog.locator('.modal-body p')).to_have_text(
            [lines[0], lines[2]])

    # choosing the archives sends the whole form, with the files and the
    # hidden fields, and the reply adds the new calculation to the table
    @pytest.mark.parametrize('selector, files, fields', [
        ('#hazard_archive', ['job.zip', 'other.zip'],
         [['calculation_type', 'hazard'], ['archive', 'job.zip'],
          ['archive', 'other.zip'], ['database', 'openquake2']]),
        ('.btn-file input', ['risk.zip'],
         [['calculation_type', 'risk'], ['archive', 'risk.zip'],
          ['hazard_job_id', '42']])])
    def test_run_upload(self, calc_table, selector, files, fields):
        page, _ = calc_table
        # no refresh, so that only the reply to the upload adds the job
        page.evaluate('closeTimer()')
        # Playwright does not show the body of a request with files, so
        # record in the page the fields of the forms sent
        page.evaluate(RECORD_FORM_DATA)
        methods = []

        def reply(route):
            methods.append(route.request.method)
            route.fulfill(json=_job(43))
        page.route('**/v1/calc/run', reply)
        page.locator(selector).set_input_files(files=[
            {'name': name, 'mimeType': 'application/zip', 'buffer': b'PK'}
            for name in files])
        expect(EnginePage(page).get_job_row(43)).to_be_visible()
        assert methods == ['POST']
        assert page.evaluate('window.sentFormData') == [fields]

    def test_continue_file_chooser(self, calc_table):
        # a click on the Continue button reaches the file input laid over
        # it by the stylesheet, which opens the file chooser
        page, _ = calc_table
        page.evaluate('closeTimer()')
        button = EnginePage(page).get_job_row(42).locator('.btn-file')
        with page.expect_file_chooser() as chooser:
            button.click()
        assert chooser.value.element.get_attribute('name') == 'archive'
        expect(button).to_have_text('Continue')

    @pytest.mark.parametrize('event', ['cancel', 'focus'])
    def test_continue_dialog_closed(self, calc_table, event):
        page, jobs = calc_table
        # no refresh until the dialog is closed
        page.evaluate('closeTimer()')
        # a click on Continue opens the file dialog and freezes the table,
        # so that a refresh cannot remove the input of the dialog;
        # dispatch_event runs the handlers without opening a real dialog
        EnginePage(page).get_job_row(42).locator(
            '.btn-file').dispatch_event('click')
        assert page.evaluate('calculation_table.can_be_rendered') is False
        if event == 'cancel':
            page.locator('.btn-file input').dispatch_event('cancel')
        else:
            # browsers without the cancel event give the focus back to the
            # window; the table is unfrozen 1 second later
            page.evaluate("window.dispatchEvent(new Event('focus'))")
        # the table is refreshed again after closing the dialog (before,
        # it stayed frozen if the dialog was cancelled)
        jobs.append(_job(43))
        page.evaluate('setTimer()')
        expect(EnginePage(page).get_job_row(43)).to_be_visible(
            timeout=10_000)

    def test_stale_list_reply(self, calc_table):
        page, jobs = calc_table
        page.evaluate('closeTimer()')
        # keep the list requests unanswered in pending, to answer them
        # below in the reverse order; this route takes precedence over the
        # one of the fixture, added before
        pending = []
        page.route(LIST_URL, lambda route: pending.append(route))
        for _ in range(2):
            with page.expect_request(LIST_URL) as req:
                page.evaluate('fetch_calc_page()')
        # wait until the second request reaches the route; Firefox may
        # never pass the first one, since the second request aborts it
        for _ in range(100):
            if any(route.request == req.value for route in pending):
                break
            page.wait_for_timeout(50)
        [latest] = [route for route in pending if route.request == req.value]
        stale = [route for route in pending if route is not latest]
        # the second request aborts the first one, so that the reply to
        # the first one (e.g. for the page shown before) is ignored
        latest.fulfill(json=[_job(43)])
        expect(EnginePage(page).get_job_row(43)).to_be_visible()
        for route in stale:
            try:
                route.fulfill(json=[_job(42)])
            except PlaywrightError:
                pass  # the request was aborted
        # nothing signals that a late reply has been handled, so give it
        # the time to be rendered
        page.wait_for_timeout(1000)
        expect(EnginePage(page).get_job_row(43)).to_be_visible()
        expect(EnginePage(page).get_job_row(42)).to_have_count(0)

    def test_no_leaked_globals(self, calc_table):
        # the check of the engine version assigned an undeclared ajax
        # variable at load time, and the traceback loop an undeclared s
        page, jobs = calc_table
        page.evaluate('closeTimer()')
        # a failed job, to have the Traceback button
        jobs[:] = [_job(44, status='failed')]
        page.evaluate('fetch_calc_page()')
        # answer the traceback request with a list of lines
        page.route('**/v1/calc/44/traceback', lambda route: route.fulfill(
            json=['Traceback (most recent call last):', 'ValueError: x']))
        EnginePage(page).get_job_row(44).get_by_role(
            'link', name='Traceback').click()
        expect(page.locator('#errorDialog .modal-body')).to_contain_text(
            'ValueError: x')
        for name in ['ajax', 's']:
            assert page.evaluate(f'typeof window.{name}') == 'undefined'


@pytest.mark.parametrize('user', [1], indirect=True)
@pytest.mark.parametrize('application_mode', ['RESTRICTED'], indirect=True)
def test_outputs_table(authenticated_page, user, test_credentials,
                       tmp_path):
    # the outputs page renders the list of outputs with its template; the
    # job is in the database, with an empty datastore, while the list of
    # outputs is served by the test
    page = authenticated_page
    username = test_credentials['username']
    job_id = dbcmd('create_job', str(tmp_path), 'classical', 'Outputs',
                   username)
    try:
        dbcmd('update_job', job_id,
              {'status': 'complete', 'is_running': False})
        h5py.File(tmp_path / f'calc_{job_id}.hdf5', 'w').close()
        outputs = [
            dict(id=1, name='Hazard Curves', type='hcurves', size_mb=0.5,
                 outtypes=['csv', 'xml']),
            dict(id=2, name='Uniform Hazard Spectra', type='uhs',
                 size_mb=None, outtypes=['csv'])]
        page.route(f'**/v1/calc/{job_id}/result/list',
                   lambda route: route.fulfill(json=outputs))
        page.goto(urljoin(page.url, f'/engine/{job_id}/outputs'))
        rows = page.locator('#output_table > tbody > tr')
        expect(rows).to_have_count(2)
        expect(rows.locator('> td:nth-child(2)')).to_have_text(
            ['Hazard Curves', 'Uniform Hazard Spectra'])
        expect(rows.nth(0).get_by_role('link')).to_have_text(
            ['Download csv', 'Download xml'])
        expect(rows.nth(1).get_by_role('link')).to_have_text(
            ['Download csv'])
    finally:
        dbcmd('del_calc', job_id, username, False)
