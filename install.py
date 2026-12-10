# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4 expandtab
#
# Copyright (C) 2020-2026 GEM Foundation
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
"""
Universal installation script for the OpenQuake engine.
Four installation methods are supported:

1. "server" installation, i.e. system-wide installation on /opt/openquake
2. "devel_server" installation, i.e. developement system-wide installation on
    /opt/openquake
3. "user" installation on $HOME/openquake
4. "devel" installation on $HOME/openquake from the engine repository

To disinstall use the --remove flag, which remove the services and the
directories /opt/openquake/venv or $HOME/openquake.
The calculations will NOT be removed since they live in
/opt/openquake/oqdata or $HOME/oqdata.
You have to remove the data directories manually, if you so wish.
"""
import os
import re
import sys
import json
import glob
import stat
import shutil
import secrets
import getpass
import tempfile
import tomllib
import argparse
import platform
import subprocess
from urllib.request import urlopen, Request

try:
    # used for "server" modes only, not available on windows
    import pwd
except ModuleNotFoundError:
    pass

VENV_ERROR = ("venv is missing! Please see the documentation of your "
              "Operating System to install it")
try:
    import ensurepip  # noqa
except ImportError:
    sys.exit("ensurepip is missing; on Ubuntu the solution is to install "
             "python3-venv with apt")
try:
    import venv
except ImportError:
    # check platform
    if sys.platform != "win32":
        sys.exit(VENV_ERROR)
    elif os.path.exists("python\\python._pth.old"):
        print("Installing on Windows")
    else:
        sys.exit(VENV_ERROR)

PYVER = sys.version_info
if PYVER < (3, 11, 0):
    sys.exit(f"Error: you need at least Python 3.11, but you have "
             f"{'.'.join(map(str, sys.version_info))}")

# check macOS
if sys.platform == "darwin":
    mac_version_str = platform.mac_ver()[0]
    major_version = int(mac_version_str.split(".")[0])
    if major_version < 15:
        sys.exit(f"Error: macOS {mac_version_str} is not supported. "
                 "Version 15 or higher is required.")

CDIR = os.path.dirname(os.path.abspath(__file__))


def remove_venv_msg(pyvenv):
    return f"""Found pre-existing venv {pyvenv}
If you proceeed you will have to reinstall manually any software other
than the engine that you may have there. Proceed? [y/N]"""


class server:
    """
    Parameters for a server installation (with root permissions)
    """
    INST_TYPE = 'server'

    #
    # For server and devel_server we do not (yet) support changing venv
    # if we support changing venv, we need also to replace CFG and other
    # dependent fields with methods
    #
    NOVENV = False
    VENV = "/opt/openquake/venv"
    CFG = os.path.join(VENV, "openquake.cfg")
    OQ = "/usr/bin/oq"
    OQDATA = "/opt/openquake/oqdata"
    ETC = "/etc/openquake"
    DBPATH = os.path.join(OQDATA, "db.sqlite3")
    USER = "openquake"

    @classmethod
    def config(cls, authkey):
        # the authkey is the key of the internal API, which the users need
        # to reach the engine from their calculations: it is random
        return f"""[server]
    host = localhost
    dbfile = {cls.DBPATH}
    [webapi]
    authkey = {authkey}
    [directory]
    """

    @classmethod
    def manage_py(cls):
        return os.path.join(cls.VENV, 'lib',
                            f'python{PYVER[0]}.{PYVER[1]}',
                            'site-packages', 'openquake',
                            'server', 'manage.py')


class devel_server(server):
    """
    Parameters for a development on server installation (with root permissions)
    """
    INST_TYPE = 'devel_server'

    @classmethod
    def manage_py(cls):
        return os.path.join('openquake', 'server', 'manage.py')


class user:
    """
    Parameters for a user installation
    """
    INST_TYPE = 'user'

    NOVENV = False

    if sys.platform == "win32":
        if os.path.exists("python\\python._pth.old"):
            VENV = r"C:\Program Files\\OpenQuake\\python"
            OQ = os.path.join(VENV, "\\Scripts\\oq")
            OQDATA = os.path.expanduser("~\\oqdata")
        else:
            VENV = os.path.expanduser("~\\openquake")
            OQ = os.path.join(VENV, "\\Scripts\\oq")
            OQDATA = os.path.expanduser("~\\oqdata")
    else:
        VENV = os.path.expanduser("~/openquake")
        OQ = os.path.join(VENV, "/bin/oq")
        OQDATA = os.path.expanduser("~/oqdata")

    CFG = os.path.join(VENV, "openquake.cfg")
    CONFIG = ""
    USER = None

    @classmethod
    def manage_py(cls):
        if sys.platform == "win32":
            return os.path.join(cls.VENV, 'lib',
                                'site-packages', 'openquake',
                                'server', 'manage.py')
        return os.path.join(cls.VENV, 'lib',
                            f'python{PYVER[0]}.{PYVER[1]}',
                            'site-packages', 'openquake',
                            'server', 'manage.py')


class devel(user):
    """
    Parameters for a devel installation (same as user)
    """
    INST_TYPE = 'devel'

    @classmethod
    def manage_py(cls):
        return os.path.join('openquake', 'server', 'manage.py')


PACKAGES = """It looks like you have an installation from packages.
Please remove it with `sudo apt remove oq-python38` on Debian derivatives
or with `sudo yum remove python3-oq-engine` on Red Hat derivatives.
Then give the command `sudo rm -rf /opt/openquake /etc/openquake/openquake.cfg`
"""
SERVICE = """\
[Unit]
Description=The OpenQuake Engine {service}
Documentation=https://github.com/gem/oq-engine/
After={afterservice}

[Service]
User=openquake
Group=openquake
Environment=
EnvironmentFile={django_secret_file}
WorkingDirectory={OQDATA}
ExecStart=/opt/openquake/venv/bin/oq {command}
Type=exec
Restart=always
RestartSec=30
KillMode=control-group
TimeoutStopSec=10

[Install]
WantedBy=multi-user.target
"""
# Keep this list in sync with openquake/server/postinstall.py. The installer
# must also work when downloaded on its own, before openquake is installed,
# so it can not import the object from openquake/server/postinstall.py
STANDALONE_APP_INFO = [
    # All engine Django app need oq-platform-standalone
    {"pkg": "oq-platform-standalone", "name": None, "ver": "~=2.19.1"},
    # Django apps to install
    {"pkg": "oq-platform-ipt", "name": "openquakeplatform_ipt",
     "ver": "~=1.22.1"},
    {"pkg": "oq-platform-taxonomy", "name": "openquakeplatform_taxonomy",
     "ver": "~=1.2.1"},
    {"pkg": "django-gem-taxonomy", "name": "django_gem_taxonomy",
     "ver": "~=1.5.1"},
]
# WARNING: don't touch the "]" alone just above: it is used by oq-builder:..build.sh
#          script to identify the end of STANDALONE_APP_INFO

GEM_WHEELS_URL = "https://wheelhouse.openquake.org/gem261118/"

def install_standalone(pycmd, apps=STANDALONE_APP_INFO):
    """Install the optional Django applications using the target Python."""
    errors = []
    for app in apps:
        try:
            print(f"Applications {app['pkg']} are not installed yet \n")
            subprocess.check_call(
                [pycmd, "-m", "pip", "install",
                 "--no-index", "--no-cache-dir",
                 "--find-links", GEM_WHEELS_URL,
                 app["pkg"] + app["ver"]])
            subprocess.check_call([pycmd, "-m", "pip", "check"])
        except subprocess.CalledProcessError:
            raise
        except Exception as exc:
            # for instance if somebody removed a wheel from the wheelhouse
            errors.append(f"{exc}: could not install {app['pkg']}")
    return errors


def python_exe(inst):
    """
    Path of the python executable to use for the installation: the current
    one when --novenv is given, else the python inside the virtualenv.
    """
    if inst.NOVENV:
        return sys.executable
    if sys.platform == "win32":
        if os.path.exists("python\\python._pth.old"):
            return inst.VENV + "\\python.exe"
        return inst.VENV + "\\Scripts\\python.exe"
    return inst.VENV + "/bin/python3"


def ensure(pip=None, pyvenv=None):
    """
    Create venv and install pip
    """
    try:
        if pyvenv:
            if os.path.exists(pyvenv):
                if input(remove_venv_msg(pyvenv)).lower() == "y":
                    shutil.rmtree(pyvenv)
                else:
                    sys.exit(0)
            venv.EnvBuilder(with_pip=True).create(pyvenv)
        else:
            subprocess.check_call([pip, "-m", "ensurepip", "--upgrade"])
    except subprocess.CalledProcessError as exc:
        if "died with <Signals.SIGABRT" in str(exc):
            if pyvenv:
                shutil.rmtree(pyvenv)
            raise RuntimeError(
                f"Could not execute ensurepip --upgrade: {exc} (probably "
                f"you are using the system Python {sys.executable})")


def latest_pypi_version():
    """
    Version of the latest stable release on pypi, i.e. '3.24.1'
    """
    with urlopen("https://pypi.org/pypi/openquake.engine/json") as resp:
        content = resp.read()
    return json.loads(content)["info"]["version"]


# the first version installed from the sources with pyproject.toml
MIN_VERSION = (3, 27)


def source_ref(version, from_fork):
    """
    Convert "version" into the git reference (branch or tag) of the sources
    """
    # in actions triggered by forks we want the sources of master
    if from_fork:
        return "master"
    # with no version we install the latest stable release
    if version is None:
        return f"v{latest_pypi_version()}"
    mo = re.match(r"(\d+\.\d+)+", version)
    if mo:
        return "engine-" + mo.group(0)
    return version


def check_venv(inst, args, usage):
    """
    Checks on the virtual environment and on the user running the script.
    """
    if inst in (devel, devel_server) and args.version is not None:
        sys.exit("Error: --version is not supported for devel installs; "
                 "the local repository is used")

    if args.novenv and args.venv:
        sys.exit("Error: --novenv and --venv are mutually exclusive")

    # check venv
    if args.novenv:
        if inst in (server, devel_server):
            sys.exit("Error: --novenv is not supported for server installs")
        # install in the current Python environment
        inst.VENV = sys.prefix
        inst.NOVENV = True
    elif sys.prefix != sys.base_prefix:
        sys.exit("You are inside a virtual environment! Please deactivate")

    # server and devel_server installs are linux only and with fixed venv
    if inst in (server, devel_server):
        if sys.platform != "linux":
            sys.exit("Error: this installation method is meant for linux!")
        if args.venv:
            sys.exit("Error: --venv with server install is not supported")
        if getpass.getuser() != "root":
            sys.exit(
                "Error: you cannot perform a server or devel_server "
                "installation unless you are root. If you do not have "
                "root permissions, you can install the engine in user "
                "mode.\n\n" + usage)

    if args.venv:
        inst.VENV = os.path.abspath(os.path.expanduser(args.venv))

    # check user
    if inst not in (server, devel_server) and getpass.getuser() == "root":
        sys.exit("Error: you cannot perform a user or devel installation"
                 " as root.")
    elif inst is devel:
        if shutil.which("git") is None:
            raise RuntimeError("git is missing, please install it")
        try:
            branch = subprocess.check_output(
                ['git', 'branch', '--show-current']).decode('utf8').strip()
        except subprocess.CalledProcessError:
            raise RuntimeError('install.py must be called from the engine '
                               f'repository, not from {os.getcwd()}')
        print(f'Devel install on branch {branch}')


def check_packages(inst):
    """
    Check for a pre-existing installation from packages or a conflicting
    symlink.
    """
    if (inst in (server, devel_server)
            and os.path.exists("/etc/openquake/openquake.cfg")):
        sys.exit(PACKAGES)
    if (inst in (server, devel_server) and os.path.exists(inst.OQ)
            and os.readlink(inst.OQ) != f"{inst.VENV}/bin/oq"):
        sys.exit(f"Error: there is already a link {inst.OQ}->"
                 f"{os.readlink(inst.OQ)}; please remove it")


def parse_extras(extras):
    """
    Convert "impact,aelo" into the list ['impact', 'aelo']
    """
    return [name.strip() for name in extras.split(",") if name.strip()]


def check_extras(inst, extras):
    """
    The optional dependencies can be installed only for devel installs, and
    they must be listed in the optional-dependencies of pyproject.toml
    """
    names = parse_extras(extras)
    if not names:
        return
    if inst not in (devel, devel_server):
        sys.exit("Error: --extras is supported only for devel installs")
    with open(os.path.join(CDIR, "pyproject.toml"), "rb") as f:
        known = tomllib.load(f)["project"]["optional-dependencies"]
    unknown = [name for name in names if name not in known]
    if unknown:
        sys.exit(f"Error: unknown extras {unknown}; the available ones are "
                 f"{sorted(known)}")


def check_version(inst, version):
    """
    Refuse the versions older than 3.27: this installer takes the sources
    and reads the dependencies from pyproject.toml, which is available only
    from 3.27 on
    """
    if inst in (devel, devel_server):
        return
    if version is None:  # the latest stable release on pypi
        version = latest_pypi_version()
    mo = re.match(r"(?:engine-|v)?(\d+)\.(\d+)", version)
    if mo is None:  # a branch name: nothing to check
        return
    if (int(mo.group(1)), int(mo.group(2))) < MIN_VERSION:
        sys.exit(f"Error: version {version} cannot be installed with this "
                 "installer, which supports only the versions 3.27 and "
                 "later (or a branch). Please install it with the "
                 "install.py of that version, or use version=engine-3.27 "
                 "or a later one.")


def before_checks(inst, args, usage):
    """
    Checks to perform before the installation
    """
    check_venv(inst, args, usage)
    check_version(inst, args.version)
    check_extras(inst, args.extras)
    check_packages(inst)


# this is only called for user or server installations
def latest_commit(branch):
    # Get the token from the environment variable provided by GitHub Actions
    # (if available)
    token = os.getenv('GITHUB_TOKEN')
    url = "https://api.github.com/repos/GEM/oq-engine/commits/" + branch
    # Create a request object and add the header (if present)
    req = Request(url)
    if token:
        req.add_header('Authorization', f'token {token}')
    with urlopen(req) as f:
        js = json.loads(f.read())
    return js["sha"]


def fix_version(commit, venv):
    """
    Fix the file baselib/__init__.py with the git version
    """
    if sys.platform == "win32":
        path = "/lib/site-packages/openquake/baselib/__init__.py"
    else:
        path = "/lib/python*/site-packages/openquake/baselib/__init__.py"
    [fname] = glob.glob(venv + path)
    lines = []
    for line in open(fname):
        if line.startswith("__version__ = ") and "-git" not in line:
            vers = line.split("=")[1].strip()[1:-1]  # i.e. '3.12.0'
            lines.append(f'__version__ = "{vers}-git{commit}"\n')
        else:
            lines.append(line)
    with open(fname, "w") as f:
        f.write("".join(lines))


def create_openquake_user(inst):
    """
    Create the 'openquake' system user, if needed.
    """
    if inst not in (server, devel_server):
        return

    try:
        pwd.getpwnam("openquake")
    except KeyError:
        subprocess.check_call(["useradd", "-m", "-U", "openquake"])
        print("Created user openquake")


def create_dbdir(inst):
    """
    Create the data directory, if needed.
    """
    if os.path.exists(inst.OQDATA):
        return
    os.makedirs(inst.OQDATA)
    if inst in (server, devel_server):
        subprocess.check_call(["chown", "openquake", inst.OQDATA])


def upgrade_pip(pycmd, noupgrade):
    """
    Upgrade pip and wheel inside the virtualenv.
    """
    upgrade = [] if noupgrade else ["--upgrade"]
    if sys.platform != "win32":
        ensure(pip=pycmd)
        subprocess.check_call(
            [pycmd, "-m", "pip", "install"] + upgrade + ["pip", "wheel"])
    elif os.path.exists("python\\python._pth.old"):
        subprocess.check_call(
            [pycmd, "-m", "pip", "install"] + upgrade
            + ["pip", "wheel", "urllib3"])
    else:
        subprocess.check_call([pycmd, "-m", "ensurepip"] + upgrade)
        subprocess.check_call(
            [pycmd, "-m", "pip", "install"] + upgrade
            + ["pip", "wheel", "urllib3"])


def git_zip_url(commit):
    """
    URL of the zip archive of the engine at the given commit.
    """
    return f"https://github.com/gem/oq-engine/archive/{commit}.zip"


def install_sources(inst, pycmd, version, from_fork, upgrade):
    """
    Install the engine from the sources of a github branch or tag. The
    dependencies are resolved from pyproject.toml, taking only the binary
    wheels of the GEM wheelhouse.
    """
    commit = latest_commit(source_ref(version, from_fork))
    print("Installing commit", commit)
    index = ["--no-index", "--no-cache-dir",
             "--find-links", GEM_WHEELS_URL]
    with tempfile.TemporaryDirectory() as tmp:
        custom_env = os.environ.copy()
        custom_env["TMPDIR"] = tmp  # Linux/macOS
        custom_env["TEMP"] = tmp    # Windows
        subprocess.check_call(
            [pycmd, "-m", "pip", "install"] + upgrade + index
            + [git_zip_url(commit), "--no-clean"], env=custom_env)
    fix_version(commit, inst.VENV)


def install_engine(inst, pycmd, version, from_fork, noupgrade, extras):
    """
    Install the engine itself, from the local repo or from the sources of a
    github branch or tag.
    """
    upgrade = [] if noupgrade else ["--upgrade"]
    if inst in (devel, devel_server):  # install from the local repo
        names = ",".join(["test"] + parse_extras(extras))
        subprocess.check_call(
            [pycmd, "-m", "pip", "install", "--no-index", "--no-cache-dir",
             "--find-links", GEM_WHEELS_URL, "-e", f"{CDIR}[{names}]"])
    else:
        install_sources(inst, pycmd, version, from_fork, upgrade)
    subprocess.check_call([pycmd, "-m", "pip", "check"])


def create_cfg(inst):
    """
    Create the server openquake.cfg file, unless it already exists.
    """
    if inst not in (server, devel_server):
        return
    if os.path.exists(inst.CFG):
        print(f"There is an old file {inst.CFG}; it will not be "
              f"overwritten, but consider updating it with\n"
              f"{inst.config('<a random key>')}")
    else:
        with open(inst.CFG, "w") as cfg:
            cfg.write(inst.config(secrets.token_urlsafe(32)))
        print(f"Created {inst.CFG}")


def oq_path(inst):
    """
    Path of the 'oq' executable in the target environment.
    """
    if inst.NOVENV:
        exe = "oq.exe" if sys.platform == "win32" else "oq"
        return os.path.join(os.path.dirname(sys.executable), exe)
    if sys.platform == "win32":
        return f"{inst.VENV}\\Scripts\\oq"
    return f"{inst.VENV}/bin/oq"


def create_symlink(inst, oqreal):
    """
    Create the /usr/bin/oq symlink for server installations.
    """
    if inst in (server, devel_server) and not os.path.exists(inst.OQ):
        os.symlink(oqreal, inst.OQ)


def activation_message(inst):
    """
    Print the instructions to activate the virtualenv.
    """
    if inst in (server, devel_server) or inst.NOVENV:
        return
    if sys.platform == "win32":
        print(f"Please activate the virtualenv with {inst.VENV}"
              f"\\Scripts\\activate.bat (in CMD) or {inst.VENV}"
              "\\Scripts\\activate.ps1 (in PowerShell)")
    else:
        print(f"Please activate the venv with source {inst.VENV}"
              "/bin/activate")


def create_services(inst):
    """
    Create and start the systemd services for server installations.
    """
    if not (inst in (server, devel_server)
            and os.path.exists("/run/systemd/system")):
        return
    for service in ["webui"]:
        service_name = f"openquake-{service}.service"
        service_path = "/etc/systemd/system/" + service_name
        secret_dir = "/etc/openquake"
        secret_name = "django_secret.env"
        secret_file = os.path.join(secret_dir, secret_name)
        afterservice = "network.target"
        command = service + " -s start"
        if not os.path.exists(service_path):
            with open(service_path, "w") as f:
                srv = SERVICE.format(
                    service=service,
                    afterservice=afterservice,
                    django_secret_file=secret_file,
                    OQDATA=inst.OQDATA,
                    command=command,
                )
                f.write(srv)
        openquake_user = pwd.getpwnam("openquake")
        if not os.path.isdir(secret_dir):
            os.mkdir(secret_dir)
        os.chmod(secret_dir, stat.S_IRWXU)
        os.chown(secret_dir,
                 openquake_user.pw_uid,
                 openquake_user.pw_gid)
        if not os.path.exists(secret_file):
            with open(secret_file, "w") as f:
                key = "".join(
                    secrets.choice(
                        "abcdefghijklmnopqrstuvwxyz0123456789!@#$%^&*(-_=+)")
                    for i in range(50))
                f.write(f"DJANGO_SECRET_KEY='{key}'\n")
        os.chmod(secret_file, stat.S_IRUSR | stat.S_IWUSR)
        # openquake is not a system user, so when its last login session ends
        # (e.g. after `sudo -i -u openquake`) systemd-logind removes its IPC
        # objects (RemoveIPC=yes), including the semaphores of the running
        # calculations, which then fail with BrokenProcessPool; with lingering
        # the user is never considered logged out and its IPC objects are kept
        subprocess.check_call(["loginctl", "enable-linger", "openquake"])
        os.chown(secret_file,
                 openquake_user.pw_uid,
                 openquake_user.pw_gid)
        # create or upgrade the database before starting the WebUI: run by
        # gunicorn with the documented unit, the ExecStartPre check
        # (python -m openquake.server.postinstall) stops the service if the
        # database is outdated, and run by `oq webui start` the WebUI would
        # upgrade it at startup, at the same time as any `oq engine
        # --upgrade-db` run after the installation; the upgrade is done as
        # the user openquake, the owner of the database (runuser also sets
        # USER and LOGNAME, so that the engine uses the database directly
        # and not through the WebUI)
        subprocess.check_call(
            ["runuser", "-u", "openquake", "--",
             oq_path(inst), "engine", "--upgrade-db"], cwd=inst.OQDATA)
        subprocess.check_call(["systemctl", "enable", "--now", service_name])
        subprocess.check_call(["systemctl", "start", service_name])


def success_message(inst, oqreal):
    """
    Print the final success message and a test command.
    """
    if inst in (devel, devel_server):
        return
    path = os.path.join(
        inst.VENV, "demos", "hazard", "AreaSourceClassicalPSHA", "job.ini")
    msg = (
        "You can run a test calculation with the command\n"
        f"{oqreal} engine --run {path}")
    print("The engine was installed successfully.\n" + msg)


def install(inst, version, from_fork, noupgrade, extras):
    """
    Install the engine in one of the four possible modes
    """
    create_openquake_user(inst)
    create_dbdir(inst)

    if not inst.NOVENV:
        # recreate the openquake venv
        ensure(pyvenv=inst.VENV)
        print(f"Created {inst.VENV}")

    # store in the venv dir a file specifying the type of installation (server,
    # user, devel, devel_server)
    if inst.VENV:
        inst_type_file_path = os.path.join(inst.VENV, 'INST_TYPE')
        with open(inst_type_file_path, 'w') as inst_type_file:
            inst_type_file.write(inst.INST_TYPE)

    pycmd = python_exe(inst)

    upgrade_pip(pycmd, noupgrade)
    install_engine(inst, pycmd, version, from_fork, noupgrade,
                   extras)

    errors = install_standalone(pycmd)

    create_cfg(inst)

    oqreal = oq_path(inst)
    print("Compiling python/numba modules")
    subprocess.run([oqreal, "--version"])  # compile numba

    create_services(inst)

    create_symlink(inst, oqreal)
    activation_message(inst)
    success_message(inst, oqreal)

    return errors


def remove(inst):
    """
    Remove the virtualenv directory. In case of a server installation, also
    remove the systemd services.
    """
    if inst in (server, devel_server):
        for service in ["webui"]:
            service_name = f"openquake-{service}.service"
            service_path = "/etc/systemd/system/" + service_name
            if os.path.exists(service_path):
                subprocess.check_call(["systemctl", "stop", service_name])
                print("stopped " + service_name)
                os.remove(service_path)
                print("removed " + service_name)
        subprocess.check_call(["systemctl", "daemon-reload"])
    if inst.NOVENV:
        print("Not removing the current Python environment")
    elif os.path.exists(inst.VENV):
        shutil.rmtree(inst.VENV)
        print(f"{inst.VENV} has been removed")
    if inst in (server, devel_server):
        if os.path.exists(server.OQ):
            os.remove(server.OQ)
            print(f"{server.OQ} has been removed")
        if os.path.exists(server.ETC):
            shutil.rmtree(server.ETC)
            print(f"{server.ETC} has been removed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "inst",
        choices=["server", "user", "devel", "devel_server"],
        nargs="?",
        help="the kind of installation you want")
    parser.add_argument("--venv", help="venv directory")
    parser.add_argument("--novenv", action="store_true",
                        help="install in the current Python environment")
    parser.add_argument("--noupgrade", action="store_true",
                        help="not use '--upgrade' in pip install calls")
    parser.add_argument("--remove", action="store_true",
                        help="disinstall the engine")
    parser.add_argument("--version",
                        help="version to install (default stable)")
    parser.add_argument(
        "--extras", default="",
        help="comma-separated optional dependencies to install, "
        "e.g. impact,aelo (devel installs only)")
    # NOTE: This flag should be set when installing the engine from an action
    #       triggered by a fork
    parser.add_argument(
        "--from_fork", dest="from_fork", action="store_true",
        help=argparse.SUPPRESS)
    parser.set_defaults(from_fork=False)
    args = parser.parse_args()
    if args.inst:
        # set inst to the class named as the string args.inst
        inst = globals()[args.inst]
        before_checks(inst, args, parser.format_usage())
        if args.remove:
            remove(inst)
        else:
            errors = install(inst, args.version, args.from_fork,
                             args.noupgrade, args.extras)
            if errors:
                # NB: even if one of the tools is missing, the engine will work
                sys.exit('\n'.join(errors))
    else:
        sys.exit("Please specify the kind of installation")
