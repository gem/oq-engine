(server)=

# Server and WebUI

## Advanced configurations and Authentication support

### Installation with the universal installer

The OpenQuake Engine server supports authentication provided by [Django](https://docs.djangoproject.com/en/stable/topics/auth/) and its backends.

When installing the OpenQuake Engine with the universal installer please refer to {ref}`Universal installer <universal>`.

The `local_settings.py` file must be located under the folder `openquake/server` of the oq-engine repository.

For example if you clone the repository in the folder `/opt/openquake/src/oq-engine/` you must place the file in `/opt/openquake/src/oq-engine/openquake/server`.

If you only download the install.py file and run the installation, the `local_settings.py` file must be located in `/opt/openquake/venv/lib/python3.11/site-packages/openquake/server` (replacing python3.11 with the actual python version).

Then, copy the contents of `openquake/server/local_settings.py.server` into `openquake/server/local_settings.py`.

The above settings override the variables specified in the Django settings.py file, to make the WebUI behave properly in the context of a multi-user server installation.
For instance, `APPLICATION_MODE = 'RESTRICTED'` enables the authentication backend to restrict the use of the web interface to authorized users.

When authentication is enabled, `ALLOWED_HOSTS` must list the host names used to reach the server (e.g. `ALLOWED_HOSTS = ['example.org', 'localhost', '127.0.0.1']`): the WebUI refuses to start with the default `'*'`, since the links sent by email, e.g. to reset a password, are built from the host of the request. The host names can also be given with the `OQ_ALLOWED_HOSTS` environment variable (comma-separated); a value in `local_settings.py` takes precedence.

#### Configure the STATIC_ROOT folder

STATIC_ROOT is the full, absolute path to your static files folder.
Please remember to create the folder `/var/www` and set the ownership to the user `openquake`.

```console
sudo mkdir /var/www
sudo chown -R openquake /var/www/
```

#### Configure the engine temporary folder

By default, the engine stores temporary files into the system temporary directory. In case you want to use a different directory, you can customize it through the `/opt/openquake/openquake.cfg` configuration file. For instance, after creating the folder `/opt/openquake/tmp`, add to `/opt/openquake/openquake/cfg`:

```yaml
[directory]
    custom_tmp = /opt/openquake/tmp
```

You can also setup a cron job in order to automatically delete old temporary files.

#### Configure the directory to store the server user access log

By default, user access information is logged through the standard Django logger.
In order to write such information to a file, for instance to be digested by Fail2Ban, the variable `WEBUI_ACCESS_LOG_DIR` is specified in `local_settings.py`.

In that case the file `webui-access.log` will be created inside the specified directory.
Please note that the directory must be created if it does not exist yet.
Furthermore, the user `openquake` must own that directory.

```console
sudo mkdir /var/log/oq-engine
sudo chown -R openquake /var/log/oq-engine
```

```{warning}
The `[dbserver]` section of `openquake.cfg` does not exist anymore.
Starting from version 3.27 its keys live in the `[server]` section:

- `host`, `receiver_host` and `receiver_ports` keep their names;
- `file` has been renamed `dbfile`;
- the `port` key has been removed;
- the `oq dbserver` command and the DbServer daemon have been removed.

Versions up to 3.26, including the LTS release 3.23, still use the
`[dbserver]` section with the `file` key, so the configuration files
must be updated when upgrading.
```

#### Configuring the database host

If the database file is on the local machine, there is nothing to do
since the universal installer already writes in the `openquake.cfg`
file a section

```
[server]
host = localhost
dbfile = /path/to/db.sqlite3
```

If the database is on a different machine, you have to edit the file and
specify the correct host name.

#### Upgrade the database to host users and sessions

```console
cd /opt/openquake/src/oq-engine/openquake/server
sudo -u openquake /opt/openquake/venv/bin/python3 manage.py migrate
```

#### Install fixtures for cookie consent

```console
cd /opt/openquake/src/oq-engine/openquake/server
sudo -u openquake /opt/openquake/venv/bin/python3 manage.py loaddata ./fixtures/0001_cookie_consent_required_plus_hide_cookie_bar.json
```

If the current installation requires Google Analytics, please add the `GOOGLE_ANALYTICS_TOKEN` to `local_settings.py` and install another optional fixture:

```console
cd /opt/openquake/src/oq-engine/openquake/server
sudo -u openquake /opt/openquake/venv/bin/python3 manage.py loaddata ./fixtures/0002_cookie_consent_analytics.json
```

Required or optional cookies or groups of them can be added, removed or edited via the Django Admin interface.
New custom cookies can be managed similarly to what is done in `openquake/server/templates/engine/includes/cookie_analytics.html`.
Please refer to `https://django-cookie-consent.readthedocs.io/en/latest/` for further details on how to customize cookies in Django.

#### Add a new local superuser

```console
cd /opt/openquake/src/oq-engine/openquake/server
sudo -u openquake /opt/openquake/venv/bin/python3 manage.py createsuperuser
```

#### Setup static files

To setup static files in Django, issue the following commands, making sure to refer to the actual folder where the engine was installed or cloned (see above):

```console
cd /opt/openquake/src/oq-engine/openquake/server
sudo -u openquake /opt/openquake/venv/bin/python3 manage.py collectstatic
```
The commands must be run as the `openquake` user and the installation must be of kind `server` or `devel_server`.
If, for any reason, the commands are not available in the path, you can use the following syntax:

```console
python3 -m openquake.server.manage <subcommand>
```

#### Groups support

Users can be part of groups. Members of the same group can have access to any calculation and output produced by any member of that group; only the owner of a calculation can delete it.


#### Users and groups management

Users and groups can be managed via the Django admin interface, available at `/admin` when `LOCKDOWN` is enabled (e.g. if `APPLICATION_MODE = 'RESTRICTED'`).


#### Authentication using PAM
Authentication can rely on system users through `PAM`, the [Pluggable Authentication Module](https://en.wikipedia.org/wiki/Pluggable_authentication_module). To use this feature [python-pam](https://github.com/FirefighterBlu3/python-pam) and [django-pam](https://github.com/cnobile2012/django-pam) extensions must be installed and activated. To activate them copy the contents of `openquake/server/local_settings.py.pam` into `openquake/server/local_settings.py` and upgrade the database:

```console
cd /opt/openquake/src/oq-engine/openquake/server
sudo -u openquake /opt/openquake/venv/bin/python3 manage.py migrate
```

Then restart the `WebUI` service.

This feature is available on _Linux only_ and the WebUI process owner must be member of the `shadow` group.

Mapping of unix groups isn't supported at the moment.

#### Two-factor authentication
When authentication is enabled, the WebUI can also require a second factor,
i.e. a code generated by an authenticator app (TOTP), or one of the backup
tokens given to the user. Since the login without the browser
(`/accounts/ajax_login/`) is then refused, this is meant for services used
only through the WebUI, not by the QGIS plugin or by `oq postzip`. To
activate it, install
[django-two-factor-auth](https://github.com/jazzband/django-two-factor-auth),
add `REQUIRE_2FA = True` to `openquake/server/local_settings.py` (or set the
environment variable `OQ_REQUIRE_2FA=1`) and upgrade the database:

```console
cd /opt/openquake/src/oq-engine/openquake/server
sudo -u openquake /opt/openquake/venv/bin/pip install django-two-factor-auth
sudo -u openquake /opt/openquake/venv/bin/python3 manage.py migrate
```

Then restart the `WebUI` service. At their next login, users who have no
device yet are asked to register one, by scanning a QR code with an
authenticator app. They can see their backup tokens following the link
`account security` in the header. If a user loses both the device and the
backup tokens, an administrator can remove the device, so that a new one is
registered at the next login:

```console
cd /opt/openquake/src/oq-engine/openquake/server
sudo -u openquake /opt/openquake/venv/bin/python3 manage.py reset2fa <username>
```

## Running in production

On a production system, [nginx](http://nginx.org/en/) + [gunicorn](http://gunicorn.org/) is the recommended software stack to run the WebUI.

### gunicorn

*gunicorn* is an optional dependency: install it with `pip install "openquake.engine[server]"` (it is not installed by default).
Set the following directives in the `[Service]` section of
`/etc/systemd/system/openquake-webui.service`:
```ini
WorkingDirectory=/opt/openquake/src/oq-engine/openquake/server
ExecStartPre=/opt/openquake/venv/bin/python -m openquake.server.postinstall
ExecStart=/opt/openquake/venv/bin/gunicorn --bind 127.0.0.1:8800 --workers N --timeout 1200 wsgi:application
```
where `N` is the number of workers. 
Refer to the official Gunicorn documentation for the optimal choice of this value based on your system's hardware specifications.

Run `sudo systemctl daemon-reload` after editing the unit. On each service start
or restart, the pre-start command checks the engine schema before running
Django migrations and standalone app postinstall hooks. It runs once using
the service's existing user and environment file. Gunicorn starts only after
the pre-start command succeeds.

If the engine schema is missing or outdated, the check stops startup before
Django migrations run or Gunicorn launches. See `journalctl -u openquake-webui`
for the error and instructions to run `oq engine --upgrade-db`.
The server installer upgrades the engine schema before starting the WebUI
service. If you need to create or upgrade the engine database manually, stop
the WebUI, back up the database if it exists, run the upgrade as the database
owner, and start the WebUI again:
```console
sudo systemctl stop openquake-webui
if sudo test -f /opt/openquake/oqdata/db.sqlite3; then
    sudo cp /opt/openquake/oqdata/db.sqlite3 /opt/openquake/oqdata/db.sqlite3.bak
fi
sudo -u openquake /opt/openquake/venv/bin/oq engine --upgrade-db
sudo systemctl start openquake-webui
```

### Two installations on the same machine

The installer does not allow two server installations on the same machine. Manually, you could create two
different virtual environments, use different ports for the WebUI and use different systemd services,
however we advice against that approach. Engine calculations tend to be resource hungry, so calculations
running on the first installation could run out of memory and break also the second installation. We
recommend implementing standard server installations on containers, with memory limits and process
limits.

### Using Environment Variables in systemd Units

Systemd has Environment directive which sets environment variables for executed processes. It takes a space-separated list of variable assignments. This option may be specified more than once in which case all listed variables will be set. If the same variable is set twice, the later setting will override the earlier setting. If the empty string is assigned to this option, the list of environment variables is reset, all prior assignments have no effect.

### Limit systemd services with control group (slice)

If you need to set a limit on the resources available for the OpenQuake service, Systemd offers a simple solution to create resource limits for a service,
a unit type called "slice".

This is a control group, which may apply limits that affect all processes in this slice/control group.

To create a slice called webui.slice:

```console
systemctl edit openquake-webui.slice

[Unit]
Description=OpenQuake Webui Slice
Before=slices.target

[Slice]
MemoryAccounting=true
MemoryMax=10G
CPUAccounting=true
CPUQuota=50%
TasksMax=4096
```

Edit the webui.service file:
```console
systemctl edit --full openquake-webui.service
```

and add in the [Service] section:
```console
Slice=openquake-webui.slice
```

After changing systemd config files a reload of the daemon is required and a restart of the service:

```console
systemctl daemon-reload
systemctl stop openquake-webui.service
systemctl start openquake-webui.service
```

To check if the service is in the correct control group, run:

```console
systemctl status  openquake-webui.service
```

### nginx

*gunicorn* does not serve static content itself thus a frontend like *nginx* is needed. Static files are collected by `manage.py collectstatic` into `STATIC_ROOT`, and *nginx* must serve them from there.

Please refer to the nginx installation istructions for your operating system.

*nginx* must be configured to act as a reverse proxy for *gunicorn* and to provide static
content (see [documentation](https://docs.gunicorn.org/en/stable/deploy.html)).

When the reverse proxy is configured, add the following to `openquake/server/local_settings.py`:
```python
USE_REVERSE_PROXY = True
```

***

## Getting help
If you need help or have questions/comments/feedback for us, you can subscribe to the OpenQuake users mailing list: https://groups.google.com/g/openquake-users
