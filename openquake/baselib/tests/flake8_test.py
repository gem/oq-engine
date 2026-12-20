# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2023, GEM Foundation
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
Test of flake8 violations
"""
import io
import os
import ast
import inspect
import importlib
import unittest
from contextlib import redirect_stdout
from importlib.util import resolve_name
from pathlib import Path
import pytest
from openquake import qa_tests_data
from openquake.calculators import tests
from openquake.hazardlib.gsim import registry

QA_DIR = os.path.dirname(qa_tests_data.__file__)
REPO = os.path.dirname(
    os.path.dirname(
        os.path.dirname(
            os.path.dirname(__file__))))
MAX_FUN_LEN = 79
SKIP_DIRS = []


# like os.walk, but skipping the directories in SKIP_DIRS
def _walk(root):
    for cwd, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        yield cwd, dirs, files


def _long_funcs(module, maxlen):
    out = []
    code = open(module.__file__, encoding='utf-8').read()
    assert 'numpy.''random.''seed' not in code, module.__file__
    tree = ast.parse(code, module.__file__)
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef):
            dotname = '%s.%s' % (module.__name__, node.name)
            args = node.args.args
            if len(args) > 15:
                raise SyntaxError('%s has more than 15 arguments: %s'
                                  % (dotname, [a.arg for a in args]))
            doc = ast.get_docstring(node)
            # Adjust start line to skip the docstring if present
            if (doc and isinstance(node.body[0], ast.Expr)
                    and isinstance(node.body[0].value, ast.Constant)):
                start_line = node.body[0].end_lineno + 1
                # First line after docstring
            else:
                start_line = node.lineno + 1
                # First line after function definition
            numlines = node.end_lineno - start_line
            if numlines > maxlen:
                out.append((dotname, numlines))
    return out


def get_long_funcs(mod_or_pkgs, maxlen):
    """
    :returns: functions longer than maxlen
    """
    out = set()
    for mod_or_pkg in mod_or_pkgs:
        mod_or_pkg = importlib.import_module(mod_or_pkg)
        if hasattr(mod_or_pkg, '__path__'):  # is a package
            [pkg_path] = mod_or_pkg.__path__
            n = len(pkg_path)
            for cwd, dirs, files in os.walk(pkg_path):
                if all(os.path.basename(f) != '__init__.py' for f in files):
                    # the current working directory is not a subpackage
                    continue
                for f in files:
                    if f.endswith('.py'):
                        # PKGPATH/subpackage/module.py -> subpackage.module
                        # works at any level of nesting
                        name = (mod_or_pkg.__name__ + cwd[n:].replace(
                            os.sep, '.') + '.' + os.path.basename(f[:-3]))
                        mod = importlib.import_module(name)
                        out.update(_long_funcs(mod, maxlen))
        else:  # is a module
            out.update(_long_funcs(mod_or_pkg, maxlen))
    return sorted(out, key=lambda x: x[1], reverse=True)


# F82 selects the pyflakes errors that are always serious:
# F821 undefined name, F822 undefined name in __all__,
# F823 local variable referenced before assignment
def test_serious_violations():
    try:
        from flake8.main import application
    except ImportError:
        raise unittest.SkipTest('no flake8 installed')

    app = application.Application()
    buf = io.BytesIO()
    with redirect_stdout(buf) as out:
        out.buffer = buf
        app.run([REPO, '--select', 'F82',
                 '--extend-exclude', ','.join(SKIP_DIRS)])
    assert out.getvalue().decode('utf8') == ''


# cut & paste from github may cause the following invisible
# characters to creep inside the codebase
def test_annoying_character():
    object_replacement_character = b'\xef\xbf\xbc'
    for cwd, dirs, files in _walk(REPO):
        for f in files:
            fname = os.path.abspath(os.path.join(cwd, f))
            if os.path.exists(fname) and fname.endswith(
                    ('changelog', '.txt', '.md', '.rst', '.csv', '.py')):
                data = open(fname, 'rb').read()
                if object_replacement_character in data:
                    for i, line in enumerate(open(fname, 'rb'), 1):
                        if b'\xef\xbf\xbc' in line:
                            raise ValueError('%s:%d: %s' % (fname, i, line))


# check that CSV files use UTF-8 encoding
def test_csv():
    for cwd, dirs, files in _walk(REPO):
        for f in files:
            if f.endswith('.csv'):
                fname = os.path.abspath(os.path.join(cwd, f))
                with open(fname, newline='', encoding='utf8') as f:
                    try:
                        f.read()
                    except UnicodeDecodeError as exc:
                        raise ValueError('%s: %s' % (fname, exc))


def test_forbid_long_funcs():
    long_funcs = get_long_funcs(['openquake.baselib',
                                 'openquake.hazardlib',
                                 'openquake.commonlib',
                                 'openquake.risklib',
                                 'openquake.calculators',
                                 'openquake.engine',
                                 'openquake.sep',
                                 'openquake._unc',
                                 ], MAX_FUN_LEN)
    if long_funcs:
        raise RuntimeError(long_funcs)


def test_init_files():
    """
    All the subdirectories of the openquake package containing Python files
    (here or in subdirectories) must be packages, i.e. they must contain
    a file __init__.py; pure data directories do not need it
    """
    oq_dir = os.path.join(REPO, 'openquake')
    for cwd, dirs, files in os.walk(oq_dir):
        dirs[:] = [d for d in dirs if d != '__pycache__']
        if cwd == oq_dir or 'data' in cwd or ('schema/upgrades' in cwd
                                              or 'schema\\upgrades' in cwd):
            continue  # no check for the root directory data directories
        pyfiles = [f for f in files if f.endswith('.py')]
        if pyfiles == ['__init__.py'] and not dirs:
            raise RuntimeError(f'Empty package {cwd}')
        elif pyfiles and '__init__.py' not in pyfiles:
            raise RuntimeError(f'Missing __init__.py in {cwd}')


def test_get_basin_term():
    # make sure the basin terms have the right signature
    modules = set(cls.__module__ for cls in registry.values())
    for name in modules:
        mod = importlib.import_module(name)
        if hasattr(mod, '_get_basin_term'):
            args = inspect.getfullargspec(mod._get_basin_term).args[:3]
            if args != ['C', 'ctx', 'region']:
                msg = f'{mod.__name__}._get_basin_term has a wrong signature '
                raise RuntimeError(msg + str(args))


@pytest.mark.parametrize('name', ['classical', 'logictree'])
def test_README(name):
    clsname = f'{name.capitalize()}TestCase'
    cases = set()
    for line in open(os.path.join(QA_DIR, name, 'README.md')):
        c = line.split('|')[1].replace(r'\_', '_').strip()
        if c.startswith('case_'):
            cases.add(c)
    cases = sorted(cases)
    cls = getattr(getattr(tests, name + "_test"), clsname)
    test_cases = sorted(c[5:] for c in dir(cls) if '_case_' in c)
    if set(cases) - set(test_cases):
        raise RuntimeError(f'Untested {set(cases) - set(test_cases)}')
    if set(test_cases) - set(cases):
        raise RuntimeError(f'Undocumented {set(test_cases) - set(cases)}')
    for c, tc in zip(cases, test_cases, strict=True):
        assert c == tc

# Include function-local imports so deferring an import cannot hide a cycle.
def _imports(node):
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        yield node
    elif isinstance(node, ast.If) and ast.unparse(node.test) in {
            'TYPE_CHECKING', 'typing.TYPE_CHECKING',
            "__name__ == '__main__'", "'__main__' == __name__"}:
        for child in node.orelse:
            yield from _imports(child)
    else:
        for child in ast.iter_child_nodes(node):
            yield from _imports(child)


def _import_targets(node, package, modules):
    if isinstance(node, ast.Import):
        yield from (alias.name for alias in node.names)
        return
    base = node.module or ''
    if node.level:
        base = resolve_name('.' * node.level + base, package)
    for alias in node.names:
        child = f'{base}.{alias.name}'
        yield child if child in modules else base


def _reachable_imports(graph, module):
    pending = list(graph[module])
    reached = set()
    while pending:
        target = pending.pop()
        if target not in reached:
            reached.add(target)
            pending.extend(graph[target] - reached)
    return reached


def _circular_imports(root):
    files = {}
    for cwd, dirs, names in _walk(root / 'openquake'):
        dirs[:] = [d for d in dirs if d not in {
            '__pycache__', 'test', 'tests', 'qa_tests_data'}]
        for name in names:
            if name.endswith('.py'):
                path = Path(cwd) / name
                parts = path.relative_to(root).with_suffix('').parts
                module = '.'.join(parts).removesuffix('.__init__')
                files[module] = path

    graph = {}
    for module, path in files.items():
        package = (module if path.name == '__init__.py'
                   else module.rpartition('.')[0])
        tree = ast.parse(path.read_bytes(), filename=str(path))
        graph[module] = {
            target for node in _imports(tree)
            for target in _import_targets(node, package, files)
            if target in files and target != module}

    return {'{} -> {}'.format(source.removeprefix('openquake.'),
                              target.removeprefix('openquake.'))
            for target in graph
            for source in _reachable_imports(graph, target)
            if target in graph[source]}


def test_circular_imports():
    actual = _circular_imports(Path(REPO))
    baseline = Path(__file__).with_name('circular_imports.txt')
    known = set(baseline.read_text(encoding='utf-8').splitlines())
    new = actual - known
    assert not new, 'New circular imports:\n' + '\n'.join(sorted(new))
    stale = known - actual
    assert not stale, 'Remove fixed imports from the baseline:\n' + '\n'.join(
        sorted(stale))
