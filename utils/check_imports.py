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
(core and optional) declared in pyproject.toml.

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
The imports with a comment containing the keyword "optional-dep" on the
same line(s), i.e. `import IPython  # optional-dep`, are listed separately
too and are not considered as packages to install.

Imports inside a `try` catching ImportError/ModuleNotFoundError are
marked as "guarded", since they are optional by construction; the
guarded imports of mandatory (core) dependencies are listed separately,
since the guard is useless there.
The exit code is 1 if there are missing dependencies, 0 otherwise.
"""
import io
import os
import re
import ast
import sys
import tokenize
import tomllib
import argparse
import importlib.metadata
from collections import defaultdict

# import name -> distribution name, for the packages whose names differ
# and which may not be installed in the current venv
KNOWN = {
    'osgeo': 'gdal', 'PIL': 'pillow', 'zmq': 'pyzmq', 'fitz': 'pymupdf',
    'pymupdf': 'pymupdf', 'corsheaders': 'django-cors-headers',
    'cookie_consent': 'django-cookie-consent',
    'dateutil': 'python-dateutil', 'yaml': 'pyyaml', 'sklearn':
    'scikit-learn', 'skimage': 'scikit-image', 'cv2': 'opencv-python',
    'mpl_toolkits': 'matplotlib', 'matplotlib_scalebar':
    'matplotlib-scalebar', 'adjustText': 'adjusttext', 'docutils':
    'docutils', 'pygments': 'pygments', 'myst_parser': 'myst-parser',
    'pydata_sphinx_theme': 'pydata-sphinx-theme', 'sphinx_copybutton':
    'sphinx-copybutton', 'sphinx_design': 'sphinx-design',
    'sphinx_rtd_theme': 'sphinx-rtd-theme', 'pytest_django':
    'pytest-django', 'jose': 'python-jose', 'jwt': 'pyjwt',
    'google': 'protobuf', 'OpenGL': 'pyopengl', 'PyQt5': 'pyqt5',
    'Crypto': 'pycryptodome', 'bs4': 'beautifulsoup4', 'magic':
    'python-magic', 'dotenv': 'python-dotenv', 'ldap': 'python-ldap',
    'django_auth_ldap': 'django-auth-ldap', 'pkg_resources': 'setuptools',
    'setuptools': 'setuptools', 'distutils': 'setuptools'}

# directories and files skipped by default: the ansible tests, the
# build script (setuptools is a build requirement) and the _unc package
DEFAULT_EXCLUDES = ['ansible', 'setup.py', 'openquake/_unc']

# local (and possibly missing) files imported from sys.path, i.e.
# local_settings.py in the current folder: they are not packages
LOCAL_MODULES = {'local_settings'}

# keyword in a comment marking an import as optional, i.e.
# import IPython  # optional-dep
OPTIONAL = r'\boptional-dep\b'

IMPORT_ERRORS = {'ImportError', 'ModuleNotFoundError', 'Exception'}


def normalize(name):
    """
    Normalize a distribution name as in PEP 503
    """
    return re.sub(r'[-_.]+', '-', name).lower()


def req_name(req):
    """
    Extract the distribution name from a requirement string, i.e.
    "numpy~=2.4.6" -> "numpy"
    """
    return normalize(re.match(r'\s*([A-Za-z0-9_.\-]+)', req).group(1))


def read_deps(pyproject):
    """
    :returns: a dictionary normalized distribution name -> list of groups
        ('core' or 'extra:<name>') and the list of the groups in the order
        of pyproject.toml
    """
    with open(pyproject, 'rb') as f:
        project = tomllib.load(f)['project']
    deps = defaultdict(list)
    for req in project.get('dependencies', []):
        deps[req_name(req)].append('core')
    extras = project.get('optional-dependencies', {})
    for extra, reqs in extras.items():
        for req in reqs:
            deps[req_name(req)].append('extra:' + extra)
    return deps, ['core'] + ['extra:' + extra for extra in extras]


def _requires(dist):
    # names of the unconditional requirements of an installed distribution,
    # i.e. ignoring the ones depending on extras
    try:
        reqs = importlib.metadata.requires(dist) or []
    except importlib.metadata.PackageNotFoundError:
        return []
    return [req_name(r) for r in reqs if 'extra' not in r.partition(';')[2]]


def indirect_deps(deps):
    """
    :returns: a dictionary normalized distribution -> list of strings
        'via:<group>(<declared dist>)' for the distributions installed
        only as (transitive) requirements of the declared ones
    """
    indirect = defaultdict(set)
    for dist, groups in deps.items():
        seen = {dist}
        stack = _requires(dist)
        while stack:
            req = stack.pop()
            if req in seen:
                continue
            seen.add(req)
            if req not in deps:
                for group in groups:
                    indirect[req].add('via:%s(%s)' % (group, dist))
            stack.extend(_requires(req))
    return {dist: sorted(vias) for dist, vias in indirect.items()}


def module_to_dists():
    """
    :returns: a dictionary import name -> set of normalized distributions,
        built from the installed packages plus the KNOWN table
    """
    m2d = defaultdict(set)
    for mod, dists in importlib.metadata.packages_distributions().items():
        m2d[mod].update(normalize(d) for d in dists)
    for mod, dist in KNOWN.items():
        m2d[mod].add(normalize(dist))
    return m2d


def _catches_import_error(handler):
    # True for bare except or except clauses catching an ImportError
    if handler.type is None:
        return True
    types = (handler.type.elts if isinstance(handler.type, ast.Tuple)
             else [handler.type])
    return any(getattr(t, 'id', getattr(t, 'attr', None)) in IMPORT_ERRORS
               for t in types)


class ImportVisitor(ast.NodeVisitor):
    """
    Collect the absolute imports of a module as tuples
    (top-level name, lineno, end_lineno, guarded)
    """
    def __init__(self):
        self.imports = []
        self.guards = 0

    def visit_Try(self, node):
        guarded = any(_catches_import_error(h) for h in node.handlers)
        self.guards += guarded
        for stmt in node.body:
            self.visit(stmt)
        self.guards -= guarded
        for stmt in node.handlers + node.orelse + node.finalbody:
            self.visit(stmt)

    visit_TryStar = visit_Try

    def visit_Import(self, node):
        for alias in node.names:
            self.imports.append((alias.name.split('.')[0], node.lineno,
                                 node.end_lineno, self.guards > 0))

    def visit_ImportFrom(self, node):
        if node.level == 0 and node.module:  # skip relative imports
            self.imports.append((node.module.split('.')[0], node.lineno,
                                 node.end_lineno, self.guards > 0))


def iter_pyfiles(root, excludes):
    """
    Yield the paths of the Python files under root, skipping hidden
    directories and the excluded directories and files
    """
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d for d in dirnames if not d.startswith('.')
            and d not in excludes and d != '__pycache__'
            and os.path.join(dirpath, d) not in excludes)
        for fname in sorted(filenames):
            path = os.path.join(dirpath, fname)
            if (fname.endswith('.py') and fname not in excludes
                    and path not in excludes):
                yield path


def _is_local(name, path, root, local_tops):
    # True if the module is part of the scanned tree or is a sibling
    # of the importing file (typical for scripts and tests)
    if name in local_tops:
        return True
    dirname = os.path.dirname(path)
    while True:
        if (os.path.exists(os.path.join(dirname, name + '.py')) or
                os.path.isdir(os.path.join(dirname, name))):
            return True
        if os.path.samefile(dirname, root) or dirname in ('', '/'):
            return False
        dirname = os.path.dirname(dirname)


def _optional_lines(source):
    # line numbers of the comments containing the keyword OPTIONAL
    lines = set()
    try:
        for tok in tokenize.tokenize(io.BytesIO(source).readline):
            if tok.type == tokenize.COMMENT and re.search(
                    OPTIONAL, tok.string, re.IGNORECASE):
                lines.add(tok.start[0])
    except (tokenize.TokenError, SyntaxError):
        pass
    return lines


def collect_imports(root, excludes):
    """
    :returns: two dictionaries top-level module -> list of
        (path, lineno, guarded) for the external imports, the second one
        for the imports marked with an "optional-dep" comment
    """
    local_tops = {name[:-3] if name.endswith('.py') else name
                  for name in os.listdir(root)}
    stdlib = set(sys.stdlib_module_names) | {'__future__'}
    found = defaultdict(list)
    optional = defaultdict(list)
    for path in iter_pyfiles(root, excludes):
        try:
            with open(path, 'rb') as f:
                source = f.read()
            tree = ast.parse(source, path)
        except (SyntaxError, ValueError) as exc:
            print('Could not parse %s: %s' % (path, exc), file=sys.stderr)
            continue
        visitor = ImportVisitor()
        visitor.visit(tree)
        optlines = _optional_lines(source) if visitor.imports else set()
        for name, lineno, end_lineno, guarded in visitor.imports:
            if name in stdlib or _is_local(name, path, root, local_tops):
                continue
            marked = optlines.intersection(range(lineno, end_lineno + 1))
            dic = optional if marked else found
            dic[name].append((os.path.relpath(path, root), lineno, guarded))
    return found, optional


def _group_key(groups, order):
    # sorting key of a row: core first, then the extras in the order of
    # pyproject.toml, then the indirect dependencies and the missing ones
    if not groups:
        return len(order) + 1
    elif groups[0].startswith('via:'):
        return len(order)
    return min(order.index(g) for g in groups)


def classify(found, deps, indirect, m2d, order):
    """
    :returns: a list of rows (module, dists, groups, nfiles, guarded)
        where groups is a list of strings, empty if missing; the rows
        are sorted by group and then by module name
    """
    rows = []
    for mod in found:
        dists = m2d.get(mod) or {normalize(mod)}
        groups = sorted({g for d in dists for g in deps.get(d, [])},
                        key=order.index)
        if not groups:  # look at the transitive dependencies
            groups = sorted({g for d in dists for g in indirect.get(d, [])})
        guarded = all(g for _, _, g in found[mod])
        rows.append((mod, sorted(dists), groups,
                     len({p for p, _, _ in found[mod]}), guarded))
    rows.sort(key=lambda row: (_group_key(row[2], order), row[0].lower()))
    return rows


def _show_locations(locations):
    # print the importing files, one per line, with the line numbers;
    # guarded imports are marked with a "*"
    bypath = defaultdict(list)
    for path, lineno, guarded in locations:
        bypath[path].append('%d%s' % (lineno, '*' if guarded else ''))
    for path, linenos in bypath.items():
        print('    %s:%s' % (path, ','.join(linenos)))


def show(rows, found, verbose):
    """
    Print the report and return the number of missing and indirect modules
    """
    fmt = '%-20s %-22s %-32s %5s  %s'
    print(fmt % ('module', 'distribution', 'provided by', 'files', 'guard'))
    print('-' * 90)
    missing = indirect = 0
    prev = None
    for mod, dists, groups, nfiles, guarded in rows:
        status = ' '.join(groups) if groups else 'MISSING'
        missing += not groups
        via = bool(groups) and groups[0].startswith('via:')
        indirect += via
        group = 'via' if via else groups[0] if groups else 'MISSING'
        if prev is not None and group != prev:  # separate the groups
            print()
        prev = group
        print(fmt % (mod, ','.join(dists), status, nfiles,
                     'guarded' if guarded else ''))
        if verbose or not groups or via:
            _show_locations(found[mod])
    return missing, indirect


def show_guarded_core(rows, found):
    """
    Print the imports of mandatory dependencies protected by a try/except
    ImportError, which makes no sense since they are always installed.
    Return the number of such imports
    """
    n = 0
    for mod, dists, groups, _, _ in rows:
        if 'core' not in groups:
            continue
        locs = [loc for loc in found[mod] if loc[2]]
        if not locs:
            continue
        if n == 0:
            print('\nGuarded imports of mandatory dependencies:')
        print('%s (%s)' % (mod, ','.join(dists)))
        _show_locations(locs)
        n += len(locs)
    return n


def show_local_modules(local):
    """
    Print the imports of the LOCAL_MODULES; they should be guarded,
    since the files may be missing
    """
    if not local:
        return
    print('\nLocal modules searched in sys.path (not packages):')
    for mod in sorted(local, key=str.lower):
        print(mod)
        _show_locations(local[mod])


def show_optional(optional):
    """
    Print the imports marked with an "optional-dep" comment
    """
    if not optional:
        return
    print('\nOptional imports (marked with "# optional-dep"):')
    for mod in sorted(optional, key=str.lower):
        print(mod)
        _show_locations(optional[mod])


def show_settings(root, excluded):
    """
    Print the scanned folder, the excluded directories and files and the
    modules considered local
    """
    print('Scanned folder: %s' % root)
    print('Excluded directories and files: %s' %
          (', '.join(sorted(excluded)) or '-'))
    print('Local modules: %s\n' % ', '.join(
        sorted(LOCAL_MODULES, key=str.lower)))


def unused_deps(rows, deps):
    """
    :returns: the declared distributions never imported directly
    """
    used = {d for _, dists, groups, _, _ in rows
            if groups and not groups[0].startswith('via:') for d in dists}
    return sorted(d for d in deps if d not in used)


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
    root = os.path.abspath(args.root)
    pyproject = args.pyproject or os.path.join(root, 'pyproject.toml')
    names = args.exclude + ([] if args.no_default_excludes
                            else DEFAULT_EXCLUDES)
    excludes = {os.path.join(root, e) if os.sep in e else e for e in names}
    show_settings(root, names)
    deps, order = read_deps(pyproject)
    found, optional = collect_imports(root, excludes)
    local = {mod: found.pop(mod) for mod in LOCAL_MODULES if mod in found}
    rows = classify(found, deps, indirect_deps(deps), module_to_dists(),
                    order)
    missing, indirect = show(rows, found, args.verbose)
    print('-' * 90)
    print('%d external modules, %d missing, %d only indirect '
          '(* = guarded import)' % (len(rows), missing, indirect))
    nguarded = show_guarded_core(rows, found)
    if nguarded:
        print('%d guarded imports of mandatory dependencies' % nguarded)
    show_local_modules(local)
    show_optional(optional)
    print()
    unused = unused_deps(rows, deps)
    if unused:
        print('Declared but never imported directly: %s' % ', '.join(unused))
    return 1 if missing else 0


if __name__ == '__main__':
    sys.exit(main())
