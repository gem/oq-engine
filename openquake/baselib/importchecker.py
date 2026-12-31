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
(core and optional) declared in pyproject.toml. The entry point is
:func:`check_imports`, returning an :class:`ImportReport`; the defaults
(known import names, excluded files, local modules, optional keyword)
are KNOWN, DEFAULT_EXCLUDES, LOCAL_MODULES and OPTIONAL, to be passed
explicitly to :func:`check_imports`.
The command line interface is utils/check_imports.py.

Each external top-level module is classified as

- core: provided by `[project.dependencies]`
- extra:<name>: provided by `[project.optional-dependencies]`
- via:<group>(<dist>): not declared, but installed as a dependency of
  the declared distribution <dist> (it works by accident, better declare it)
- MISSING: not provided by any declared dependency

The local modules are local files searched in sys.path (like
local_settings.py), not packages: they are listed separately.
The imports with a comment containing the optional keyword on the
same line(s), i.e. `import IPython  # optional-dep`, are listed separately
too and are not considered as packages to install.

Imports inside a `try` catching ImportError/ModuleNotFoundError are
marked as "guarded", since they are optional by construction; the
guarded imports of mandatory (core) dependencies are listed separately,
since the guard is useless there.
"""
import io
import os
import re
import ast
import sys
import tokenize
import tomllib
import importlib.metadata
from collections import defaultdict

IMPORT_ERRORS = {'ImportError', 'ModuleNotFoundError', 'Exception'}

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
DEFAULT_EXCLUDES = ['ansible', 'setup.py', 'openquake/_unc', 'venv', "build"]

# local (and possibly missing) files imported from sys.path, i.e.
# local_settings.py in the current folder: they are not packages
LOCAL_MODULES = {'local_settings'}

# keyword in a comment marking an import as optional, i.e.
# import IPython  # optional-dep
OPTIONAL = 'optional-dep'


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


def module_to_dists(known=None):
    """
    :param known: a dictionary import name -> distribution name, for the
        packages whose names differ and which may not be installed
    :returns: a dictionary import name -> set of normalized distributions,
        built from the installed packages plus the known table
    """
    m2d = defaultdict(set)
    for mod, dists in importlib.metadata.packages_distributions().items():
        m2d[mod].update(normalize(d) for d in dists)
    for mod, dist in (known or {}).items():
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


def _optional_lines(source, optional_kw):
    # line numbers of the comments containing the keyword optional_kw
    lines = set()
    if not optional_kw:
        return lines
    regex = r'\b%s\b' % re.escape(optional_kw)
    try:
        for tok in tokenize.tokenize(io.BytesIO(source).readline):
            if tok.type == tokenize.COMMENT and re.search(
                    regex, tok.string, re.IGNORECASE):
                lines.add(tok.start[0])
    except (tokenize.TokenError, SyntaxError):
        pass
    return lines


def collect_imports(root, excludes, optional_kw=None):
    """
    :returns: two dictionaries top-level module -> list of
        (path, lineno, guarded) for the external imports, the second one
        for the imports marked with a comment containing optional_kw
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
        optlines = (_optional_lines(source, optional_kw)
                    if visitor.imports else set())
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


def _is_via(groups):
    # True for the modules provided only by indirect dependencies
    return bool(groups) and groups[0].startswith('via:')


def _show_locations(locations):
    # print the importing files, one per line, with the line numbers;
    # guarded imports are marked with a "*"
    bypath = defaultdict(list)
    for path, lineno, guarded in locations:
        bypath[path].append('%d%s' % (lineno, '*' if guarded else ''))
    for path, linenos in bypath.items():
        print('    %s:%s' % (path, ','.join(linenos)))


def _show_modules(title, dic):
    # print a title and the modules in dic with their locations
    if not dic:
        return
    print('\n' + title)
    for mod in sorted(dic, key=str.lower):
        print(mod)
        _show_locations(dic[mod])


class ImportReport(object):
    """
    Result of :func:`check_imports`. The attributes are

    - rows: list of (module, dists, groups, nfiles, guarded)
    - found: dictionary module -> list of (path, lineno, guarded)
    - local: same as found, for the local modules
    - optional: same as found, for the imports marked as optional
    - deps: dictionary distribution -> groups, from pyproject.toml
    """
    def __init__(self, root, excludes, local_modules, optional_kw, deps,
                 rows, found, local, optional):
        self.root = root
        self.excludes = excludes
        self.local_modules = local_modules
        self.optional_kw = optional_kw
        self.deps = deps
        self.rows = rows
        self.found = found
        self.local = local
        self.optional = optional

    @property
    def missing(self):
        """
        The modules not provided by any declared dependency
        """
        return [row[0] for row in self.rows if not row[2]]

    @property
    def indirect(self):
        """
        The modules provided only by indirect dependencies
        """
        return [row[0] for row in self.rows if _is_via(row[2])]

    @property
    def guarded_core(self):
        """
        A dictionary module -> locations for the imports of mandatory
        dependencies protected by a try/except ImportError, which makes
        no sense since they are always installed
        """
        dic = {}
        for mod, _, groups, _, _ in self.rows:
            locs = [loc for loc in self.found[mod] if loc[2]]
            if 'core' in groups and locs:
                dic[mod] = locs
        return dic

    @property
    def unused(self):
        """
        The declared distributions never imported directly
        """
        used = {d for _, dists, groups, _, _ in self.rows
                if groups and not _is_via(groups) for d in dists}
        return sorted(d for d in self.deps if d not in used)

    def show_settings(self):
        """
        Print the scanned folder, the excluded directories and files and
        the modules considered local
        """
        print('Scanned folder: %s' % self.root)
        print('Excluded directories and files: %s' %
              (', '.join(sorted(self.excludes)) or '-'))
        print('Local modules: %s\n' % ', '.join(
            sorted(self.local_modules, key=str.lower)))

    def show_rows(self, verbose=False):
        """
        Print the table of the external modules
        """
        fmt = '%-20s %-22s %-32s %5s  %s'
        print(fmt % ('module', 'distribution', 'provided by', 'files',
                     'guard'))
        print('-' * 90)
        prev = None
        for mod, dists, groups, nfiles, guarded in self.rows:
            status = ' '.join(groups) if groups else 'MISSING'
            via = _is_via(groups)
            group = 'via' if via else groups[0] if groups else 'MISSING'
            if prev is not None and group != prev:  # separate the groups
                print()
            prev = group
            print(fmt % (mod, ','.join(dists), status, nfiles,
                         'guarded' if guarded else ''))
            if verbose or not groups or via:
                _show_locations(self.found[mod])
        print('-' * 90)
        print('%d external modules, %d missing, %d only indirect '
              '(* = guarded import)' % (len(self.rows), len(self.missing),
                                        len(self.indirect)))

    def show(self, verbose=False):
        """
        Print the full report
        """
        self.show_settings()
        self.show_rows(verbose)
        guarded_core = self.guarded_core
        if guarded_core:
            print('\nGuarded imports of mandatory dependencies:')
            for mod, dists, _, _, _ in self.rows:
                if mod in guarded_core:
                    print('%s (%s)' % (mod, ','.join(dists)))
                    _show_locations(guarded_core[mod])
            print('%d guarded imports of mandatory dependencies' %
                  sum(len(locs) for locs in guarded_core.values()))
        _show_modules('Local modules searched in sys.path (not packages):',
                      self.local)
        _show_modules('Optional imports (marked with "# %s"):' %
                      self.optional_kw, self.optional)
        print()
        if self.unused:
            print('Declared but never imported directly: %s' %
                  ', '.join(self.unused))


def check_imports(root, pyproject=None, excludes=(), known=None,
                  local_modules=(), optional_kw=None):
    """
    Scan the Python files under root and classify the external imports
    against the dependencies declared in pyproject.toml.

    :param root: folder to scan
    :param pyproject: path to pyproject.toml (default root/pyproject.toml)
    :param excludes: names or paths of directories and files to skip;
        a name without "/" skips every directory or file with that name,
        a path with "/" is relative to root
    :param known: a dictionary import name -> distribution name
    :param local_modules: names of local files imported from sys.path
    :param optional_kw: keyword in the comments marking optional imports,
        i.e. "optional-dep" for `import IPython  # optional-dep`
    :returns: an :class:`ImportReport` instance
    """
    root = os.path.abspath(root)
    pyproject = pyproject or os.path.join(root, 'pyproject.toml')
    # the paths use "/" also on Windows: normalize them to the os.walk
    # format, otherwise they would be taken as names and never match
    excl = {os.path.normpath(os.path.join(root, e))
            if '/' in e or os.sep in e else e for e in excludes}
    deps, order = read_deps(pyproject)
    found, optional = collect_imports(root, excl, optional_kw)
    local = {mod: found.pop(mod) for mod in local_modules if mod in found}
    rows = classify(found, deps, indirect_deps(deps),
                    module_to_dists(known), order)
    return ImportReport(root, list(excludes), local_modules, optional_kw,
                        deps, rows, found, local, optional)
