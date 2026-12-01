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

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = ('Remove the two-factor authentication devices (authenticator'
            ' apps and backup tokens) of a user, who will have to register'
            ' a new device at the next login')

    def add_arguments(self, parser):
        parser.add_argument('username', help='The username of the user')

    def handle(self, *args, **kwargs):
        if not settings.REQUIRE_2FA:
            raise CommandError('REQUIRE_2FA is not set')
        # imported here since django_otp is an optional dependency
        from django_otp import devices_for_user
        username = kwargs['username']
        try:
            user = get_user_model().objects.get(username=username)
        except get_user_model().DoesNotExist:
            raise CommandError(f'User "{username}" does not exist')
        devices = list(devices_for_user(user, confirmed=None))
        for device in devices:
            device.delete()
        self.stdout.write(
            f'Removed {len(devices)} device(s) of the user "{username}"')
