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

# NB: run these tests with OQ_APPLICATION_MODE=AELO,
import re
from urllib.parse import urljoin

import pytest
from django.contrib.auth import get_user_model
from openquake.commonlib.logs import dbcmd
from openquake.server.tests.pages.login_page import LoginPage
from openquake.server.tests.pages.cookie_bar import CookieBar
from openquake.server.tests.pages.aelo_page import AeloPage
from playwright.sync_api import expect


@pytest.fixture
def aelo_form(authenticated_page):
    page = AeloPage(authenticated_page)
    page.set_location(45, 9)
    page.set_site_name('Pavia')
    page.select_asce_version('ASCE7-22')
    expect(authenticated_page.locator('#site_class')).to_have_value('BC')
    return authenticated_page


@pytest.fixture
def pending_site_classes(authenticated_page):
    page = authenticated_page
    errors = []
    pending = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    # with jQuery 3 and later the ready handlers run after the load event:
    # let the first page receive its site classes before intercepting them
    page.wait_for_function(
        'Object.keys(window.AELO.site_classes).length > 0')
    page.route('**/v1/aelo_site_classes',
               lambda route: pending.append(route))
    # Firefox delays load until the intercepted request is released.
    with page.expect_request('**/v1/aelo_site_classes'):
        page.reload(wait_until='domcontentloaded')
    # Observe the real submit event after the application's handler runs.
    page.evaluate('''() => {
        window.aeloSubmitPrevented = [];
        document.querySelector('#aelo_run_form').addEventListener(
            'submit', event => {
                window.aeloSubmitPrevented.push(event.defaultPrevented);
            });
    }''')
    return page, pending, errors


@pytest.mark.parametrize('user', [2], indirect=True)
@pytest.mark.parametrize('application_mode', ['AELO'], indirect=True)
class TestAeloFormErrors:
    @pytest.mark.parametrize('asce_version', ['ASCE7-22', 'ASCE7-16'])
    def test_site_classes_loading(self, pending_site_classes, asce_version):
        page, pending, errors = pending_site_classes
        form = AeloPage(page)
        form.set_location(45, 9)
        form.set_site_name('Pavia')
        page.locator('#asce_version').select_option(asce_version)
        assert len(pending) == 1
        assert errors == []
        site_class = page.locator('#site_class')
        expect(site_class).to_be_disabled()
        expect(site_class.locator('option')).to_have_text(
            ['-- Loading site classes... --'])
        expect(page.locator('#vs30')).to_be_disabled()
        submissions = []

        def respond_to_submission(route):
            submissions.append(route.request)
            route.fulfill(status=400, json={'error_msg': 'Try again'})

        page.route('**/v1/calc/aelo_run', respond_to_submission)
        expect(page.locator('#submit_aelo_calc')).to_be_enabled()
        page.locator('#submit_aelo_calc').click()
        assert errors == []
        assert page.evaluate('window.aeloSubmitPrevented') == [True]
        assert submissions == []
        status = page.locator('#aelo_site_classes_status')
        expect(status).to_have_text(
            'Site classes are still loading. Please wait.')
        expect(page.locator('.submit_aelo_calc_waiting')).to_be_hidden()
        expect(page.locator('#submit_aelo_calc')).to_be_enabled()
        route = pending.pop()
        response = route.fetch()
        classes = response.json()[asce_version]
        route.fulfill(response=response)
        expect(status).to_be_empty()
        expect(site_class).to_be_enabled()
        expect(site_class).to_have_value('BC')
        expected = (['BC'] if asce_version == 'ASCE7-16' else list(classes))
        expect(site_class.locator('option')).to_have_text(
            [classes[key]['display_name'] for key in expected])
        expect(page.locator('#vs30')).to_have_value(str(classes['BC']['vs30']))
        with page.expect_request('**/v1/calc/aelo_run'):
            page.locator('#submit_aelo_calc').click()
        expect(page.locator('#errorDialog')).to_be_visible()
        assert len(submissions) == 1
        assert page.evaluate('window.aeloSubmitPrevented') == [True, True]
        assert errors == []

    def test_site_classes_load_failure(self, pending_site_classes):
        page, pending, errors = pending_site_classes
        submissions = []
        page.route('**/v1/calc/aelo_run',
                   lambda route: submissions.append(route))
        pending.pop().fulfill(status=503, body='Service unavailable')
        status = page.locator('#aelo_site_classes_status')
        message = ('Unable to load site classes. '
                   'Reload the page to try again.')
        expect(status).to_have_text(message)
        form = AeloPage(page)
        form.set_location(45, 9)
        form.set_site_name('Pavia')
        for version in ('ASCE7-22', 'ASCE7-16'):
            form.select_asce_version(version)
            expect(page.locator('#site_class')).to_be_disabled()
            expect(page.locator('#site_class option')).to_have_text(
                ['-- Site classes unavailable --'])
            expect(page.locator('#vs30')).to_be_disabled()
            expect(page.locator('#submit_aelo_calc')).to_be_enabled()
            page.locator('#submit_aelo_calc').click()
            expect(status).to_have_text(message)
            expect(page.locator('.submit_aelo_calc_waiting')).to_be_hidden()
            expect(page.locator('#submit_aelo_calc')).to_be_enabled()
        assert page.evaluate('window.aeloSubmitPrevented') == [True, True]
        assert submissions == []
        assert errors == []

    def test_submit_empty_form(self, authenticated_page):
        page = authenticated_page
        button = page.locator('#submit_aelo_calc')
        expect(button).to_be_enabled()
        page.wait_for_function('!$.isEmptyObject(window.AELO.site_classes)')
        with page.expect_response('**/v1/calc/aelo_run') as response_info:
            button.click()
        response = response_info.value
        assert response.status == 400
        data = response.json()
        assert {'lon', 'lat', 'site_name', 'asce_version'}.issubset(
            data['invalid_inputs'])
        dialog = page.locator('#errorDialog')
        expect(dialog).to_be_visible()
        expect(dialog.locator('.modal-body-pre')).to_have_text(
            data['error_msg'])
        expect(page.locator('.submit_aelo_calc_waiting')).to_be_hidden()
        expect(button).to_be_enabled()
        dialog.get_by_role('button', name='Close').click()
        expect(page.locator('#lon')).to_be_focused()
        with page.expect_response('**/v1/calc/aelo_run') as response_info:
            page.locator('#lon').press('Enter')
        assert response_info.value.status == 400
        expect(dialog).to_be_visible()

    def test_vs30_highlight_after_selecting_asce(self, authenticated_page):
        page = authenticated_page
        vs30 = page.locator('#vs30')
        normal_background = vs30.evaluate(
            'input => getComputedStyle(input).backgroundColor')
        page.wait_for_function('!$.isEmptyObject(window.AELO.site_classes)')
        with page.expect_response('**/v1/calc/aelo_run') as response_info:
            page.locator('#submit_aelo_calc').click()
        assert response_info.value.status == 400
        assert 'vs30' in response_info.value.json()['invalid_inputs']
        dialog = page.locator('#errorDialog')
        expect(dialog).to_be_visible()
        expect(vs30).to_have_css('background-color', 'rgb(242, 222, 222)')
        dialog.get_by_role('button', name='Close').click()
        page.locator('#asce_version').select_option('ASCE7-22')
        expect(page.locator('#site_class')).to_have_value('BC')
        expect(vs30).to_be_disabled()
        expect(vs30).to_have_value('760')
        expect(vs30).to_have_css('background-color', normal_background)

    def test_submit_missing_inputs(self, aelo_form):
        page = aelo_form
        button = page.locator('#submit_aelo_calc')
        spinner = page.locator('.submit_aelo_calc_waiting')
        submissions = []

        def respond_to_submission(route):
            submissions.append(route.request)
            route.fulfill(status=400, json={'error_msg': 'Try again'})

        page.locator('#site_class').select_option('custom')
        page.locator('#vs30').fill('760')
        values = {'lat': ('45', 'Latitude'), 'lon': ('9', 'Longitude'),
                  'site_name': ('Pavia', 'Site name'),
                  'vs30': ('760', 'Vs30 (m/s)')}
        dialog = page.locator('#errorDialog')
        for field, (value, label) in values.items():
            # Follow the backend's existing rules; site names aren't trimmed.
            for missing in (('',) if field == 'site_name' else ('', ' ')):
                page.locator(f'#{field}').fill(missing)
                expect(button).to_be_enabled()
                with page.expect_response(
                        '**/v1/calc/aelo_run') as response_info:
                    button.click()
                response = response_info.value
                assert response.status == 400
                data = response.json()
                assert data['invalid_inputs'] == [field]
                assert label.split(' (')[0] in data['error_msg']
                expect(dialog).to_be_visible()
                expect(dialog.locator('.modal-body-pre')).to_have_text(
                    data['error_msg'])
                expect(spinner).to_be_hidden()
                expect(button).to_be_enabled()
                dialog.get_by_role('button', name='Close').click()
                expect(page.locator(f'#{field}')).to_be_focused()
                page.locator(f'#{field}').fill(value)
        # The default class supplies Vs30 despite its disabled, empty input.
        page.route('**/v1/calc/aelo_run', respond_to_submission)
        page.locator('#site_class').select_option('default')
        expect(page.locator('#vs30')).to_have_value('')
        expect(page.locator('#vs30')).to_be_disabled()
        button.click()
        expect(dialog.locator('.modal-body-pre')).to_have_text('Try again')
        assert len(submissions) == 1

    def test_submit_state_during_request(self, aelo_form):
        page = aelo_form
        dialog = page.locator('#errorDialog')
        pending = []
        page.route('**/v1/calc/aelo_run',
                   lambda route: pending.append(route))
        button = page.locator('#submit_aelo_calc')
        with page.expect_request('**/v1/calc/aelo_run'):
            button.click()
        expect(page.locator('.submit_aelo_calc_waiting')).to_be_visible()
        page.locator('#site_name').fill('Edited site')
        expect(button).to_be_disabled()
        page.locator('#site_name').fill('')
        expect(button).to_be_disabled()
        # Even a programmatic submit cannot start a second request.
        page.locator('#aelo_run_form').evaluate('form => form.requestSubmit()')
        expect(dialog).to_be_hidden()
        assert len(pending) == 1
        pending.pop().fulfill(status=400, json={'error_msg': 'Try again'})
        expect(dialog).to_be_visible()
        expect(page.locator('.submit_aelo_calc_waiting')).to_be_hidden()
        expect(button).to_be_enabled()
        dialog.get_by_role('button', name='Close').click()
        page.locator('#site_name').fill('Pavia')
        expect(button).to_be_enabled()

    def test_spinner_on_second_submission(self, aelo_form):
        pending = []
        page = aelo_form
        page.route('**/v1/calc/aelo_run',
                   lambda route: pending.append(route))
        button = page.locator('#submit_aelo_calc')
        spinner = page.locator('.submit_aelo_calc_waiting')
        for attempt in range(2):
            with page.expect_request('**/v1/calc/aelo_run'):
                button.click()
            expect(spinner).to_be_visible()
            expect(button).to_be_disabled()
            pending.pop().fulfill(status=400, json={'error_msg': 'Try again'})
            dialog = page.locator('#errorDialog')
            expect(dialog).to_be_visible()
            dialog.get_by_role('button', name='Close').click()
            expect(dialog).to_be_hidden()
            expect(spinner).to_be_hidden()
            expect(button).to_be_enabled()

    def test_spinner_static_url(self, aelo_form, settings):
        page = aelo_form
        assert page.evaluate('gem_static_url') == settings.STATIC_URL
        # Exercise URL construction with a prefix without moving the server.
        page.evaluate("gem_static_url = '/prefixed/static/'")
        pending = []
        page.route('**/v1/calc/aelo_run',
                   lambda route: pending.append(route))
        with page.expect_request('**/v1/calc/aelo_run'):
            page.locator('#submit_aelo_calc').click()
        expect(page.locator('.loading-spinner')).to_have_attribute(
            'src', '/prefixed/static/img/spinner.gif')
        pending.pop().fulfill(status=400, json={'error_msg': 'Try again'})

    def test_no_placeholder_global(self, aelo_form):
        assert aelo_form.evaluate(
            'typeof window.vs30_original_placeholder') == 'undefined'

    @pytest.mark.parametrize('jquery3', [False, True])
    def test_non_json_error(self, aelo_form, jquery3):
        page = aelo_form
        if jquery3:
            # Emulate jQuery 3's removal of jqXHR.error on this jQuery 1 page.
            page.evaluate('''() => {
                const ajax = $.ajax;
                $.ajax = function(...args) {
                    const xhr = ajax.apply(this, args);
                    delete xhr.error;
                    return xhr;
                };
            }''')
        page.route('**/v1/calc/aelo_run', lambda route: route.fulfill(
            status=502, content_type='text/html',
            body='<html><body>Bad Gateway</body></html>'))
        page.locator('#submit_aelo_calc').click()
        dialog = page.locator('#errorDialog')
        expect(dialog).to_be_visible()
        expect(dialog.locator('.modal-body-pre')).to_have_text(
            'AELO request failed (HTTP 502).')
        expect(page.locator('#submit_aelo_calc')).to_be_enabled()
        expect(page.locator('.submit_aelo_calc_waiting')).to_be_hidden()

    def test_json_error_highlights_field(self, aelo_form):
        page = aelo_form
        page.route('**/v1/calc/aelo_run', lambda route: route.fulfill(
            status=400, json={'error_msg': 'Invalid latitude',
                              'invalid_inputs': ['lat']}))
        page.locator('#submit_aelo_calc').click()
        expect(page.locator('#errorDialog')).to_be_visible()
        expect(page.locator('#errorDialog .modal-body-pre')).to_have_text(
            'Invalid latitude')
        expect(page.locator('#lat')).to_have_css(
            'background-color', 'rgb(242, 222, 222)')
        page.locator('#errorDialog').get_by_role(
            'button', name='Close').click()
        page.locator('#lat').click()
        expect(page.locator('#lat')).to_have_css(
            'background-color', 'rgb(255, 255, 255)')

    @pytest.mark.parametrize('tags', [[], ['Legacy tag']])
    def test_no_tag_controls(self, authenticated_page, tags):
        page = authenticated_page
        job = dict(id=42, owner='test_user', calculation_mode='classical',
                   status='complete', is_running=False, relevant=True,
                   description='AELO test calculation', tags=tags)
        page.route(re.compile(r'/v1/calc/list\?'),
                   lambda route: route.fulfill(json=[job]))
        page.route(re.compile(r'/v1/calc/list/count\?'),
                   lambda route: route.fulfill(json=1))
        page.reload()
        row = AeloPage(page).get_job_row(42)
        expect(row).to_be_visible()
        expect(page.locator('#tag-filters')).to_have_count(0)
        expect(page.locator('.manage-tags')).to_have_count(0)
        expect(page.locator('#calculation_table th')).to_have_text([
            'ID', 'User', 'Calculation', 'Description', 'Start time',
            'Status', 'Action'])
        expect(row.locator('td')).to_have_count(7)
        expect(page.locator('.tag-column-table')).to_have_count(0)

    def test_no_tag_refresh_without_selector(self, aelo_form):
        # Check the request synchronously, including repeated refreshes.
        requests = aelo_form.evaluate('''() => {
            $('#tag_selector').remove();
            const getJSON = $.getJSON;
            const urls = [];
            $.getJSON = function(url) {
                urls.push(url);
                return {fail: function() {}};
            };
            try {
                refresh_tag_selector();
                refresh_tag_selector();
            } finally {
                $.getJSON = getJSON;
            }
            return urls;
        }''')
        assert requests == []


@pytest.mark.parametrize("user", [0], indirect=True)
@pytest.mark.parametrize("application_mode", ["AELO"], indirect=True)
def test_aelo_ui_level_0(application_mode, authenticated_page, user,
                         client, tmp_path):
    page = AeloPage(authenticated_page)
    expect(authenticated_page.locator('#aelo_run_form')).to_have_count(0)
    expect(authenticated_page.locator('#submit_aelo_calc')).to_have_count(0)
    response = authenticated_page.request.post(
        urljoin(authenticated_page.url, '/v1/calc/aelo_run'),
        form={'lon': '9', 'lat': '45'})
    assert response.status == 403
    owner = get_user_model().objects.create_user('aelo-ui-owner')
    owner.profile.level = 2
    owner.profile.save()
    job_ids = []
    try:
        for name in ('Private site', 'Shared site'):
            job_id = dbcmd('create_job', str(tmp_path), 'classical',
                           f'AELO for {name}', owner.username)
            job_ids.append(job_id)
            dbcmd('update_job', job_id,
                  {'status': 'complete', 'is_running': False})
        private_id, shared_id = job_ids
        client.force_login(owner)
        assert client.post(
            f'/v1/calc/{shared_id}/share').status_code == 200
        authenticated_page.reload()
        shared_row = page.get_job_row(shared_id)
        expect(shared_row).to_be_visible()
        expect(page.get_job_row(private_id)).to_have_count(0)
        outputs_link = shared_row.get_by_role('link', name='Outputs')
        expect(outputs_link).to_have_attribute(
            'href', f'/engine/{shared_id}/outputs_aelo')
        for action in ('Share', 'Unshare', 'Remove', 'Abort'):
            expect(shared_row.get_by_role(
                'link', name=action, exact=True)).to_have_count(0)
        assert client.post(
            f'/v1/calc/{shared_id}/unshare').status_code == 200
        authenticated_page.reload()
        expect(page.get_job_row(shared_id)).to_have_count(0)
    finally:
        for job_id in job_ids:
            dbcmd('del_calc', job_id, owner.username, False)
        owner.delete()


@pytest.mark.parametrize("user", [1, 2], indirect=True)
@pytest.mark.parametrize("application_mode", ["AELO"], indirect=True)
def test_aelo_run_job(application_mode, authenticated_page, user):
    page = AeloPage(authenticated_page)

    page.set_location(45, 9)
    page.set_site_name("Pavia")
    page.select_asce_version("ASCE7-22")
    page.select_site_class("E")

    page.confirm_vs30_warning()

    page.select_site_class("C")
    expect(authenticated_page.locator("#site_class")).to_have_value("C")

    page.run_aelo_calc()

    job_id = page.get_job_id_from_new_job()
    page.abort_job(job_id)
    page.remove_job(job_id)


@pytest.mark.parametrize("application_mode", ["AELO"], indirect=True)
def test_cookie_bar(page, live_server, essential_cookie_groups,
                    application_mode):
    # a new visitor accepts the essential cookies from the cookie bar
    CookieBar(page, live_server.url).check_accept_essential_cookies()


@pytest.mark.parametrize("application_mode", ["AELO"], indirect=True)
def test_cookies_info_page(page, live_server, essential_cookie_groups,
                           application_mode):
    CookieBar(page, live_server.url).check_cookies_info_page()


@pytest.mark.parametrize("user", [1], indirect=True)
@pytest.mark.parametrize("application_mode", ["AELO"], indirect=True)
def test_login_logout(page, live_server, user, test_credentials,
                      application_mode):
    # log in and out by clicking on the buttons of the web interface
    LoginPage(page, live_server.url).check_login_and_logout(
        test_credentials['username'], test_credentials['password'])


@pytest.mark.parametrize("user", [1], indirect=True)
@pytest.mark.parametrize("application_mode", ["AELO"], indirect=True)
def test_login_wrong_password(page, live_server, user, test_credentials,
                              application_mode):
    LoginPage(page, live_server.url).check_wrong_password(
        test_credentials['username'])
