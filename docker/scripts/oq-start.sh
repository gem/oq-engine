#!/bin/bash
# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2019-2026 GEM Foundation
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
# This is required to load a custom  local_settings.py when 'oq webui' is used.
export PYTHONPATH=$HOME

# Upgrade DB as first step
oq engine --upgrade-db

if [ "$OQ_APPLICATION_MODE" = "RESTRICTED" ]; then
    oq_basedir=$(python -c "from openquake import baselib; print(baselib.__path__[0].rsplit('/', 2)[0])")
    for f in $(ls ${oq_basedir}/openquake/server/templates/registration/*.default.tmpl)
    do
        cp "$f" "${f%.default.tmpl}"
    done
	cd ${oq_basedir}/openquake/server
    python3 manage.py migrate
    # The superuser is created only if it does not exist yet; when no
    # password is given, generate a random one instead of a known default
    admin_user="${OQ_ADMIN_USERNAME:-admin}"
    # the username is passed through the environment, not in the code
    if ADMIN_USER="$admin_user" python3 manage.py shell -v 0 -c "import os, sys; from django.contrib.auth import get_user_model; sys.exit(0 if get_user_model().objects.filter(username=os.environ['ADMIN_USER']).exists() else 1)"; then
        echo "The WebUI superuser '$admin_user' already exists: not creating it"
    else
        admin_email="${OQ_ADMIN_EMAIL:-admin@example.com}"
        admin_pass="$OQ_ADMIN_PASSWORD"
        pass_generated=""
        if [ -z "$admin_pass" ]; then
            admin_pass=$(python3 -c "import secrets; print(secrets.token_urlsafe(12))")
            pass_generated=1
        fi
        if python3 manage.py createuser "$admin_user" "$admin_email" --level 2 "--password=$admin_pass" --no-email --staff --superuser && [ -n "$pass_generated" ]; then
            echo "Created the WebUI superuser '$admin_user' with the generated password: $admin_pass"
        fi
        unset admin_pass
    fi
fi

if [ -t 1 ]; then
    # TTY mode
    exec oq webui start 0.0.0.0:8800 -s &>> $HOME/oqdata/webui.log &
    /bin/bash
else
    # Headless mode or Run command
    exec "$@"
fi
