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

import re

from django.conf import settings
from django.contrib.auth import logout
from django.http import HttpResponseForbidden
from django.shortcuts import redirect
from django.urls import reverse

EXEMPT_URLS = [re.compile(settings.LOGIN_URL.lstrip('/'))]
if hasattr(settings, 'LOGIN_EXEMPT_URLS'):
    EXEMPT_URLS += [re.compile(expr.lstrip('/')) for expr in
                    settings.LOGIN_EXEMPT_URLS]
# views reachable with a password only, to register the second factor
SETUP_VIEWS = ('two_factor:setup', 'two_factor:qr',
               'two_factor:setup_complete', 'logout')


def _check_second_factor(request, path):
    # Called when REQUIRE_2FA is set and the user gave a valid password,
    # but not a valid token. Returns None if the page can be served, or the
    # response to send instead: users without a device can only register
    # one; the others (who logged in without being asked for a token,
    # e.g. because the device was registered in the meantime) must log in
    # again. django_otp is an optional dependency, imported only if needed
    from django.contrib.auth.views import redirect_to_login
    from django_otp import user_has_device
    if any(m.match(path) for m in EXEMPT_URLS):
        return None
    if path.startswith('v1/'):
        return HttpResponseForbidden()
    if user_has_device(request.user):
        logout(request)
        return redirect_to_login(request.get_full_path(), settings.LOGIN_URL)
    if request.path_info in [reverse(view) for view in SETUP_VIEWS]:
        return None
    return redirect('two_factor:setup')


class LoginRequiredMiddleware:
    """
    Middleware that requires a user to be authenticated to view any page other
    than LOGIN_URL. Exemptions to this requirement can be specified in
    settings via a list of regular expressions in LOGIN_EXEMPT_URLS.
    When REQUIRE_2FA is set, the users must also have passed the second
    factor (a TOTP or backup token).

    Requires authentication middleware and template context processors to be
    loaded. You'll get an error if they aren't.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        assert hasattr(request, 'user'), "The Login Required middleware\
 requires authentication middleware to be installed. Edit your\
 MIDDLEWARE_CLASSES setting to insert\
 'django.contrib.auth.middlware.AuthenticationMiddleware'. If that doesn't\
 work, ensure your TEMPLATE_CONTEXT_PROCESSORS setting includes\
 'django.core.context_processors.auth'."
        if not request.user.is_authenticated:
            path = request.path_info.lstrip('/')
            if not any(m.match(path) for m in EXEMPT_URLS):
                # The programmatic API (under '/v1/') should not return a
                # redirect to the login page, but it should return an HTTP 403
                # response code, so the API consumer (like QGIS) can manage
                # the error properly
                if path.startswith('v1/'):
                    return HttpResponseForbidden()
                else:
                    # pass the requested page as ?next=, so that after the
                    # login the user lands there (the login view accepts
                    # only pages of the same site); imported here, as in
                    # Django's login_required, since the auth views need
                    # the auth apps, which are not installed in PUBLIC mode
                    # (where the docs import this module)
                    from django.contrib.auth.views import redirect_to_login
                    return redirect_to_login(
                        request.get_full_path(), settings.LOGIN_URL)
        elif settings.REQUIRE_2FA and not request.user.is_verified():
            response = _check_second_factor(
                request, request.path_info.lstrip('/'))
            if response is not None:
                return response

        return self.get_response(request)


class PrintHeadersMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        print(f"\nRequest {request} headers:")
        for header, value in request.headers.items():
            print(f"\t{header}: {value}")
        response = self.get_response(request)
        return response
