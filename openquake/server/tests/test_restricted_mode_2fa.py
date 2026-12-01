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

# NB: run these tests with OQ_APPLICATION_MODE=RESTRICTED OQ_REQUIRE_2FA=1

import io
from base64 import b32decode
from unittest import skipUnless
import django
from django.conf import settings
from django.contrib.auth.tokens import default_token_generator
from django.core.management import call_command
from django.urls import reverse
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from openquake.server.tests.views_test import get_or_create_user

if settings.REQUIRE_2FA:  # the apps are installed only in this case
    from django_otp.oath import totp
    from django_otp.plugins.otp_static.models import StaticDevice
    from django_otp.plugins.otp_totp.models import TOTPDevice


def login_data(step, **fields):
    # POST data for a step of the login wizard of two_factor
    data = {'login_view-current_step': step}
    data.update({f'{step}-{name}': val for name, val in fields.items()})
    return data


def wrong_token(key):
    # a token different from the valid one
    return '%06d' % ((totp(key) + 1) % 10 ** 6)


def setup_data(step, **fields):
    # POST data for a step of the setup wizard of two_factor
    data = {'setup_view-current_step': step}
    data.update({f'{step}-{name}': val for name, val in fields.items()})
    return data


@skipUnless(settings.REQUIRE_2FA, 'run with OQ_REQUIRE_2FA=1')
class TwoFactorTestCase(django.test.TestCase):

    def setUp(self):
        self.user, self.password = get_or_create_user(0)
        self.client = django.test.Client()

    def add_device(self):
        # register an authenticator app and a backup token for the user
        device = TOTPDevice.objects.create(user=self.user, name='default')
        backup = StaticDevice.objects.create(user=self.user, name='backup')
        backup.token_set.create(token='backup12')
        return device

    def post_password(self, next_page='/engine/'):
        url = reverse('login') + '?next=' + next_page
        return self.client.post(url, login_data(
            'auth', username=self.user.username, password=self.password))

    def test_ajax_login_is_refused(self):
        resp = self.client.post('/accounts/ajax_login/', dict(
            username=self.user.username, password=self.password))
        self.assertEqual(resp.status_code, 403)
        self.assertIn(b'Two-factor', resp.content)
        resp = self.client.get('/v1/calc/list')
        self.assertEqual(resp.status_code, 403)

    def test_first_login_requires_registering_a_device(self):
        resp = self.post_password()
        self.assertRedirects(resp, '/engine/', fetch_redirect_response=False)
        # with the password only, the user can just register a device
        resp = self.client.get('/engine/')
        self.assertRedirects(resp, reverse('two_factor:setup'))
        self.assertEqual(self.client.get('/v1/calc/list').status_code, 403)
        resp = self.client.get(reverse('admin:index'))
        self.assertRedirects(resp, reverse('two_factor:setup'))
        # the setup wizard: welcome page, then the token of the app
        resp = self.client.post(reverse('two_factor:setup'),
                                setup_data('welcome'))
        self.assertEqual(resp.status_code, 200)
        key = b32decode(resp.context['secret_key'])
        resp = self.client.get(reverse('two_factor:qr'))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp['Content-Type'], 'image/svg+xml; charset=utf-8')
        resp = self.client.post(reverse('two_factor:setup'), setup_data(
            'generator', token=wrong_token(key)))
        self.assertContains(resp, 'Entered token is not valid')
        resp = self.client.post(reverse('two_factor:setup'), setup_data(
            'generator', token=totp(key)))
        self.assertRedirects(resp, reverse('two_factor:setup_complete'))
        self.assertTrue(TOTPDevice.objects.filter(user=self.user).exists())
        # now the user is verified
        self.assertEqual(self.client.get('/engine/').status_code, 200)
        resp = self.client.get('/v1/calc/list', HTTP_HOST='127.0.0.1')
        self.assertEqual(resp.status_code, 200)
        resp = self.client.get(reverse('two_factor:profile'))
        self.assertContains(resp, 'Backup Tokens')
        self.assertNotContains(resp, 'Disable')

    def test_login_with_token(self):
        device = self.add_device()
        resp = self.post_password()
        # the password is not enough: the token is asked
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'name="token-otp_token"')
        # NB: a GET of the login page would restart the wizard
        self.assertRedirects(self.client.get('/engine/'),
                             '/accounts/login/?next=/engine/',
                             fetch_redirect_response=False)
        resp = self.client.post(reverse('login'), login_data(
            'token', otp_token=wrong_token(device.bin_key)))
        self.assertContains(resp, 'Invalid token')
        # after a failure the tokens are refused for 1 second, doubling
        # at each further failure (protection from brute force)
        device.refresh_from_db()
        self.assertEqual(device.throttling_failure_count, 1)
        device.throttle_reset()
        resp = self.client.post(
            reverse('login') + '?next=/engine/',
            login_data('token', otp_token='%06d' % totp(device.bin_key)))
        self.assertRedirects(resp, '/engine/')

    def test_login_with_backup_token(self):
        self.add_device()
        self.post_password()
        resp = self.client.post(
            reverse('login') + '?next=/engine/',
            login_data('backup', otp_token='backup12'))
        self.assertRedirects(resp, '/engine/')
        # each backup token can be used once
        self.client.logout()
        self.post_password()
        resp = self.client.post(reverse('login'), login_data(
            'backup', otp_token='backup12'))
        self.assertEqual(resp.status_code, 200)

    def test_login_without_token_is_refused(self):
        # a session opened without the token (not possible through the
        # login page) is closed, if the user has a device
        self.add_device()
        self.client.force_login(self.user)
        resp = self.client.get('/engine/')
        self.assertRedirects(resp, '/accounts/login/?next=/engine/')
        self.assertNotIn('_auth_user_id', self.client.session)
        self.client.force_login(self.user)
        resp = self.client.get(reverse('two_factor:setup'))
        self.assertIn('/accounts/login/', resp['Location'])

    def test_disable_is_not_available(self):
        with self.assertRaises(django.urls.NoReverseMatch):
            reverse('two_factor:disable')

    def test_password_reset_does_not_log_in(self):
        self.add_device()
        uid = urlsafe_base64_encode(force_bytes(self.user.pk))
        token = default_token_generator.make_token(self.user)
        resp = self.client.get(f'/reset/{uid}/{token}')
        self.assertEqual(resp.status_code, 302)  # to the set-password URL
        resp = self.client.post(resp['Location'], dict(
            new_password1='a new long password 1234',
            new_password2='a new long password 1234'))
        self.assertRedirects(resp, reverse('password_reset_complete'),
                             fetch_redirect_response=False)
        # the user still has to log in, with the token
        self.assertRedirects(self.client.get('/engine/'),
                             '/accounts/login/?next=/engine/')

    def test_reset2fa_command(self):
        self.add_device()
        out = io.StringIO()
        call_command('reset2fa', self.user.username, stdout=out)
        self.assertIn('Removed 2 device(s)', out.getvalue())
        self.assertFalse(TOTPDevice.objects.filter(user=self.user).exists())
        # at the next login a new device must be registered
        self.post_password()
        self.assertRedirects(self.client.get('/engine/'),
                             reverse('two_factor:setup'))
