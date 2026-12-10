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

import pytest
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

# regular expressions, since in a glob the ? would not be a literal; the
# first one matches neither /v1/calc/list/count nor /v1/calc/list_tags
LIST_URL = re.compile(r'/v1/calc/list\?')
COUNT_URL = re.compile(r'/v1/calc/list/count\?')
LOG_URL = '**/v1/calc/42/log/*'
STATUS_URL = '**/v1/calc/42/status'


@pytest.fixture
def running_job_log(authenticated_page):
    # the calculation list shows a running job 42, served by the test;
    # its log has one line, then no new lines, so that the page asks for
    # the status of the job, which is kept unanswered in `pending`
    page = authenticated_page
    job = dict(id=42, owner='test_user', calculation_mode='classical',
               status='executing', is_running=True, description='Job 42',
               url='', can_manage_sharing=True, parent_id=None,
               abortable=True, size_mb=1.0,
               start_time='2026-12-10 10:00:00', relevant=True, tags=[])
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
