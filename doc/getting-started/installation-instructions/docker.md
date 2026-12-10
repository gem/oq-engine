(docker)=

# Deploying Docker container

<img src="https://upload.wikimedia.org/wikipedia/commons/7/79/Docker_%28container_engine%29_logo.png" width="150px">

To be able to deploy and run the OpenQuake Engine Docker container you need **at least** Docker version **1.10**.

A basic knowledge about [Docker](https://docs.docker.com/engine/) and how this kind of application containers work is also required.
For more information about operating system support (which includes Linux, macOS and specific versions of Windows) and on how to install Docker, please refer to the official [Docker website](https://www.docker.com/products/docker).

## Features provided

Each container includes:

- Python 3.13 from the official Docker image (for the _nightly_ image; release
  and _LTS_ images may ship a different Python version)
- Python dependencies (numpy, scipy, h5py...)
- OpenQuake Engine
- The `oq` command line tool
- The OpenQuake WebUI and API server (by default listening on port 8800)

## Available tags

Different sets of *TAGS* are provided (see below).
Images are hosted on [Docker Hub](https://hub.docker.com/r/openquake/engine/tags/).

### nightly

This container is updated on a daily basis and contains the latest code with the latest features. As the nightly binary packages is only recommended for testing and to see what the next stable version will have. It is not recommended for production.

```bash
$ docker pull docker.io/openquake/engine:nightly
```

### LTS

This container provides the long term support version of the OpenQuake Engine and its software stack. It is recommended for production.

```bash
$ docker pull docker.io/openquake/engine:LTS
```

### X.Y(.Z)

Whenever a new version of the OpenQuake Engine is released (starting from 2.2) a corresponding container providing the engine and its software stack is published and tagged. The last stable release is also available under the tag _latest_. If only the major and minor references (X.Y) are specified, the latest available corresponding version is pulled. Otherwise (X.Y.Z) the exact corresponding version is retrieved.

```bash
$ docker pull docker.io/openquake/engine:3.23
```
```bash
$ docker pull docker.io/openquake/engine:3.23.2
```
```bash
$ docker pull docker.io/openquake/engine:latest
```

## Deployment

### Docker single node deployment

Pull an image from Docker Hub (see [available-tags](https://hub.docker.com/r/openquake/engine/tags/)):

```bash
$ docker pull docker.io/openquake/engine[:TAG]
```

#### Headless mode

This modality is recommended when only the [WebUI or the API server](server.md) is used (for example as the backend for the [OpenQuake QGIS plugin](https://plugins.qgis.org/plugins/svir/)).

```bash
$ docker run --name <containername> -d -p 127.0.0.1:8800:8800  openquake/engine:nightly
```

You can show the logs of the container running:

```bash
$ docker logs <containername> --timestamp --follow
```

After the logs show that the WebUI has started (and, if authentication is enabled, after the necessary migrations have been applied),
then you can connect to [http://127.0.0.1:8800](http://127.0.0.1:8800) to be able to access the [WebUI or the API server](server.md)
(if `WEBUI_PATHPREFIX` is set, connect to `http://127.0.0.1:8800${WEBUI_PATHPREFIX}/engine/` instead).

You can stop and start again your container with the following commands:

```bash
$ docker stop <containername>
```

```bash
$ docker start <containername>
```

#### TTY mode

This modality provides the same features as the headless mode plus the ability to drive the OpenQuake Engine via the `oq` command on a terminal.

```bash
$ docker run --name <containername> -t -i -p 127.0.0.1:8800:8800 openquake/engine:nightly
```

The container prompt will appear, and you will have the possibility to run `oq` via the [command line interface](../running-calculations/unix.rst).

```bash
INFO:root:Creating the initial schema from 0000-base_schema.sql
INFO:root:Creating the versioning table revision_info
INFO:root:Executing /usr/src/oq-engine/openquake/commonlib/db/schema/upgrades/0001-job.sql
INFO:root:Executing /usr/src/oq-engine/openquake/commonlib/db/schema/upgrades/0003-output.sql
INFO:root:Executing /usr/src/oq-engine/openquake/commonlib/db/schema/upgrades/0004-job.sql
INFO:root:Executing /usr/src/oq-engine/openquake/commonlib/db/schema/upgrades/0005-index.sql
INFO:root:Executing /usr/src/oq-engine/openquake/commonlib/db/schema/upgrades/0006-checksum.sql
INFO:root:Executing /usr/src/oq-engine/openquake/commonlib/db/schema/upgrades/0007-job.sql
INFO:root:Executing /usr/src/oq-engine/openquake/commonlib/db/schema/upgrades/0008-job-tag.sql
INFO:root:Executing /usr/src/oq-engine/openquake/commonlib/db/schema/upgrades/0009-workflow.sql
INFO:root:Upgrade completed in 1.2584140300750732 seconds
openquake@a4e28beda784:~$ oq --version
3.25.0

```

After you have restarted you container (same commands as the headless mode) you can re-attach the container shell using:

```bash
$ docker attach <containername>
[openquake@b318358ee053 ~]$

```

## Remove a container or an image

To destroy a container, type:

```bash
$ docker rm <containername>
```

To remove its image:

```bash
$ docker rmi openquake/<imagename>[:TAG]
```

You can print the list of containers and images using `$ docker ps -a` and `$ docker images`. For more details please refer to the [official Docker documentation](https://docs.docker.com/engine/).

## Docker advanced options

### Environment Variables

The OpenQuake image uses the following environment variables with the default
Django settings. A custom `local_settings.py`, placed in the container as
`/home/openquake/local_settings.py`, can override the Django settings defined
by these variables, except for `OQ_APPLICATION_MODE`, which takes precedence
over local settings. The `OQ_ADMIN_*` variables are read only by the startup
script, and `DJANGO_SETTINGS_MODULE` selects the settings module itself, so
`local_settings.py` cannot replace them.

`OQ_APPLICATION_MODE`

This optional variable overrides the WebUI `APPLICATION_MODE` (_PUBLIC_ by default, running the WebUI without authentication). If it is set to _RESTRICTED_, the authentication infrastructure will be enabled, restricting the access to authorized users.

`OQ_ALLOWED_HOSTS`

The comma-separated host names used to reach the WebUI (e.g. `example.org,localhost,127.0.0.1`). It is required when `OQ_APPLICATION_MODE` is _RESTRICTED_: with authentication enabled the WebUI refuses to start without it, since the links sent by email, e.g. to reset a password, are built from the host of the request.

`OQ_ADMIN_USERNAME`

In RESTRICTED mode, this variable defines the WebUI superuser username.
When it is unset or empty, the startup script uses the username `admin`.

`OQ_ADMIN_PASSWORD`

This variable sets the WebUI superuser password. When it is unset or empty,
the startup script generates a random password and prints it once in the
container log (`docker logs <containername>`), in a line starting with
`Created the WebUI superuser`.

`OQ_ADMIN_EMAIL`

This variable sets the WebUI superuser email. When it is unset or empty, the
startup script uses `admin@example.com`.

On each startup in RESTRICTED mode, the script creates a superuser if the
specified username does not exist yet; otherwise it only prints a line
saying that the superuser already exists. If you reuse the database (e.g. with
a persistent `oqdata` volume), changing `OQ_ADMIN_USERNAME` to a new username
creates another superuser. For an existing username, changing
`OQ_ADMIN_PASSWORD` or `OQ_ADMIN_EMAIL` has no effect: update the existing
user through the WebUI or Django admin instead.

`WEBUI_PATHPREFIX`

This variable sets an optional prefix before the WebUI route `/engine/`.
It is empty by default; for example, `/path` makes the route `/path/engine/`.

`EMAIL_BACKEND`

This variable specifies the backend used by Django to send emails. In
RESTRICTED mode it defaults to `django.core.mail.backends.smtp.EmailBackend`.
With this backend, `EMAIL_HOST`, `EMAIL_PORT` and `EMAIL_PASS` must be
set, otherwise the WebUI refuses to start; `EMAIL_PASS` may be set to an
empty value (`EMAIL_PASS=`) for an SMTP server that does not require
authentication. Without an SMTP server, set
`EMAIL_BACKEND=django.core.mail.backends.console.EmailBackend`: emails are
then printed on the WebUI output (`docker logs <containername>`, or
`~/oqdata/webui.log` in TTY mode) instead of being sent.

`EMAIL_HOST`

This variable specifies the host to use for sending emails (e.g. `smtp.gmail.com`)

`EMAIL_PORT`

This variable specifies the port to use for the SMTP server defined in EMAIL_HOST

`EMAIL_USE_TLS`

This variable specifies whether to use a TLS (secure) connection when talking to the SMTP server. This is used for explicit TLS connections, generally on port 587

`EMAIL_USER`

This variable sets Django's `EMAIL_HOST_USER` setting, the username for the
SMTP server. It is also used as the sender (From) address of the password
reset emails, of the emails sent when a user is created with the
`createuser` Django management command (the startup script creates the
superuser without sending any email) and of the calculation notifications,
which are sent only in the AELO and IMPACT modes, so it must be a valid email
address accepted by the SMTP server. In RESTRICTED mode it defaults to
`noreply@openquake.org`.

To send the password reset emails from a different address, set Django's
`DEFAULT_FROM_EMAIL` setting in `local_settings.py`.

`EMAIL_PASS`

This variable sets Django's `EMAIL_HOST_PASSWORD` setting, the SMTP password.
The environment variables `EMAIL_HOST_USER` and `EMAIL_HOST_PASSWORD` are
not read by the default settings; use `EMAIL_USER` and `EMAIL_PASS` instead.

`EMAIL_SUPPORT`

This variable specifies the reply-to address of the calculation
notifications, which are sent only in the AELO and IMPACT modes, so it is not
used in RESTRICTED mode.

`DJANGO_SETTINGS_MODULE`

This variable specifies the path to the python module containing Django settings, formatted in Python path syntax, e.g. `mysite.settings`. Note that the settings module should be on the Python sys.path.


For example, configure restricted mode and SMTP in a `.env` file. Replace the
example values with your own; Docker's `--env-file` passes quotation marks as
part of the value, so do not quote the values:

```bash
OQ_APPLICATION_MODE=RESTRICTED
OQ_ALLOWED_HOSTS=localhost,127.0.0.1
OQ_ADMIN_USERNAME=example
OQ_ADMIN_PASSWORD=replace-with-a-strong-password
OQ_ADMIN_EMAIL=login@example.com
EMAIL_BACKEND=django.core.mail.backends.smtp.EmailBackend
EMAIL_HOST=smtp.example.com
EMAIL_PORT=587
EMAIL_USE_TLS=true
EMAIL_USER=login@example.com
EMAIL_PASS=replace-with-the-smtp-password
EMAIL_SUPPORT=support@example.com
DJANGO_SETTINGS_MODULE=openquake.server.settings
```

To run the docker (replacing `PATH` with the path to the directory containing the `.env` file):

```bash
$ docker run --name <containername> -d -p 127.0.0.1:8800:8800 --env-file PATH/.env openquake/engine:nightly
```

This example runs a container named `<containername>` using the `openquake/engine:nightly` image, and sets the value for the environment variables.

This binds port 8800 of the container to TCP port 8800 on 127.0.0.1 of the host machine, so the WebUI is reachable from the host machine using the url: `http://127.0.0.1:8800/engine`.

If `WEBUI_PATHPREFIX` is set to `/path`, the WebUI is reachable at
`http://127.0.0.1:8800/path/engine/` instead.

You can show the logs of the container running:

```bash
$ docker logs <containername> --timestamp --follow
```

After the logs show that the WebUI has started (and, if authentication is enabled, after the necessary migrations have been applied),
then you can connect to [http://127.0.0.1:8800](http://127.0.0.1:8800) to be able to access the [WebUI or the API server](server.md)
(if `WEBUI_PATHPREFIX` is set, connect to `http://127.0.0.1:8800${WEBUI_PATHPREFIX}/engine/` instead).


## Getting help
If you need help or have questions/comments/feedback for us, you can subscribe to the [OpenQuake users mailing list](https://groups.google.com/g/openquake-users).
