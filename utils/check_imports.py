#!/usr/bin/env python3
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
"""
Scan the Python sources of a folder with the `ast` module, collect the
imports of external packages and check them against the dependencies
(core and optional) declared in pyproject.toml. The logic is in
openquake.baselib.importchecker, where the defaults are defined.

Usage::

  python utils/check_imports.py [ROOT] [-p pyproject.toml] [-v]
                                [--exclude DIR_OR_FILE ...]
                                [--no-default-excludes]

A name without "/" in --exclude (i.e. "ansible" or "setup.py") skips
every directory or file with that name; a path with "/" is relative to
ROOT and skips only that directory or file. The names given with
--exclude are added to DEFAULT_EXCLUDES, unless --no-default-excludes
is passed.

Each external top-level module is classified as

- core: provided by `[project.dependencies]`
- extra:<name>: provided by `[project.optional-dependencies]`
- via:<group>(<dist>): not declared, but installed as a dependency of
  the declared distribution <dist> (it works by accident, better declare it)
- MISSING: not provided by any declared dependency

The modules in LOCAL_MODULES are local files searched in sys.path (like
local_settings.py), not packages: they are listed separately.
The imports with a comment containing the keyword OPTIONAL ("optional-dep")
on the same line(s), i.e. `import IPython  # optional-dep`, are listed
separately too and are not considered as packages to install.

Imports inside a `try` catching ImportError/ModuleNotFoundError are
marked as "guarded", since they are optional by construction; the
guarded imports of mandatory (core) dependencies are listed separately,
since the guard is useless there.
The exit code is 1 if there are missing dependencies, 0 otherwise.
"""
import sys
import argparse
from openquake.baselib.importchecker import (
    check_imports, KNOWN, DEFAULT_EXCLUDES, LOCAL_MODULES, OPTIONAL)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('root', nargs='?', default='.',
                        help='folder to scan (default: current directory)')
    parser.add_argument('-p', '--pyproject',
                        help='path to pyproject.toml (default: ROOT/'
                        'pyproject.toml)')
    parser.add_argument('-e', '--exclude', nargs='*', default=[],
                        help='names or paths of directories and files '
                        'to skip, in addition to %s' % DEFAULT_EXCLUDES)
    parser.add_argument('--no-default-excludes', action='store_true',
                        help='do not skip DEFAULT_EXCLUDES')
    parser.add_argument('-v', '--verbose', action='store_true',
                        help='list the importing files for every module')
    args = parser.parse_args(argv)
    excludes = args.exclude + ([] if args.no_default_excludes
                               else DEFAULT_EXCLUDES)
    report = check_imports(args.root, args.pyproject, excludes, KNOWN,
                           LOCAL_MODULES, OPTIONAL)
    report.show(args.verbose)
    return 1 if report.missing else 0


if __name__ == '__main__':
    sys.exit(main())
