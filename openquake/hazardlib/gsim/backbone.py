# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2026 GEM Foundation
#
# OpenQuake is free software: you can redistribute it and/or modify it
# under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# OpenQuake is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with OpenQuake. If not, see <http://www.gnu.org/licenses/>.

"""
Utilities for sharing central GSIM computations across branches.

A shifted GSIM class declares two methods. ``compute_adj(self, ctx, imts,
mean_stds)`` computes the central part, which is shared by the branches with
the same constructor options. It fills ``mean_stds``, the mean, sig, tau and
phi arrays, in place and returns a dictionary term -> array, which is
empty when there is nothing to share.
``apply_adj(self, ctx, imts, mean_stds, adj, *options)`` applies the
adjustment of a single branch, where ``options`` are the constructor options
that vary by branch and ``mean_stds`` holds the mean, sig, tau and phi
arrays. MetaGSIM generates ``compute`` from the two methods, so direct calls
apply the adjustment, while ContextMaker runs compute_adj once per group.
Keep the GSIM configuration fixed after construction.
"""

import inspect
import os
import pathlib

import numpy
import toml


def group_gsims(gsims):
    """Split indexed GSIMs into singles and shared computation groups."""
    singles, groups = [], {}
    for g, gsim in enumerate(gsims):
        compute_adj = type(gsim).compute_adj
        apply_adj = type(gsim).apply_adj
        key = getattr(gsim, 'central_key', None)
        if key is None or compute_adj is None or apply_adj is None:
            singles.append((g, gsim))
        else:
            group_key = (compute_adj, apply_adj, key)
            groups.setdefault(group_key, []).append((g, gsim))
    return singles, groups


def run_adjustment(gsim, ctx, imts, mean_stds, adj, apply_adj, names):
    """
    Applies apply_adj, passing the values of the constructor options named
    by names (as returned by adjustment_options) from kwargs
    """
    values = [gsim.kwargs[name] for name in names]
    apply_adj(gsim, ctx, imts, mean_stds, adj, *values)


def adjustment_options(apply_adj):
    # Extra callback arguments explicitly list branch-varying options.
    params = list(inspect.signature(apply_adj).parameters.values())
    # the first argument is the GSIM, whatever its name
    names = tuple(param.name for param in params[1:5])
    if names != ('ctx', 'imts', 'mean_stds', 'adj'):
        raise TypeError('apply_adj must start with a GSIM argument, then '
                        'ctx, imts, mean_stds, adj')
    if any(param.kind not in (param.POSITIONAL_ONLY,
                              param.POSITIONAL_OR_KEYWORD)
           for param in params):
        raise TypeError('apply_adj arguments must be positional')
    return tuple(param.name for param in params[5:])


def generate_compute(compute_adj, apply_adj):
    """
    Returns the compute method made of the central computation followed by
    the adjustment. The two functions are bound here, at class creation, so
    that a super().compute() call applies only the parent's adjustment.
    """
    names = adjustment_options(apply_adj)

    def compute(self, ctx: numpy.recarray, imts, mean, sig, tau, phi):
        mean_stds = (mean, sig, tau, phi)
        adj = compute_adj(self, ctx, imts, mean_stds)
        run_adjustment(self, ctx, imts, mean_stds, adj, apply_adj, names)

    compute.__doc__ = ("Compute mean, sig, tau and phi: the central "
                       "computation followed by the adjustment")
    return compute


def fix_toml(v, basedir=''):
    """
    Convert paths and Python objects such as arrays and CoeffsTables
    for TOML serialization.

    Keep paths inside ``basedir`` relative to it. Other absolute paths
    are serialized using their basename. With ``basedir=None``, preserve
    absolute paths.
    """
    if isinstance(v, str) and pathlib.PurePath(v).is_absolute():
        path = pathlib.PurePath(os.path.normpath(v))
        if basedir is None:
            return path.as_posix()
        if basedir and path.is_relative_to(basedir):
            return path.relative_to(basedir).as_posix()
        return path.name
    if isinstance(v, (numpy.float32, numpy.float64)):
        return float(v)
    elif isinstance(v, numpy.ndarray):
        return list(v)
    elif hasattr(v, 'to_dict'):
        return v.to_dict()
    elif hasattr(v, 'items'):
        return {k1: fix_toml(v1, basedir) for k1, v1 in v.items()}
    elif isinstance(v, list):
        return [fix_toml(x, basedir) for x in v]
    return v


def _ordered_sections(encoder, options, prefix=''):
    # Emit each table and all its children before moving to the next sibling.
    values, tables = encoder.dump_sections(options, prefix)
    if prefix and (values or not tables):
        yield f'[{prefix}]\n'
    if values:
        yield values
    for name, table in tables.items():
        section = f'{prefix}.{name}' if prefix else name
        yield from _ordered_sections(encoder, table, section)


def dump_gsim_toml(options):
    """Serialize GSIM options with modifier tables in execution order."""
    data = toml.dumps(options)
    if 'ModifiableGMPE' in data:
        data = ''.join(_ordered_sections(toml.TomlEncoder(), options))
    return data.strip()


# Convert filenames and NumPy values to their Python equivalents.
def _normalize_option(value):
    if isinstance(value, pathlib.PurePath):
        return os.fspath(value)
    if isinstance(value, numpy.ndarray):
        return _normalize_option(value.tolist())
    if isinstance(value, numpy.generic):
        return value.item()
    # TOML tables are dict subclasses which cannot be pickled
    if isinstance(value, dict):
        return {_normalize_option(key): _normalize_option(item)
                for key, item in value.items()}
    if type(value) in (list, tuple):
        return type(value)(_normalize_option(item) for item in value)
    return value


def get_central_key(gsim):
    """
    Return a TOML representation of the central constructor options.

    Parameters following ``gsim, ctx, imts, mean_stds, adj`` in the
    GSIM's ``apply_adj`` method and options in ``central_key_exclusions``
    are omitted from the key.
    Constructor options are assumed to stay fixed after instantiation.
    The key is None for an ordinary compute method or a GSIM instance
    that disables sharing.

    >>> from openquake.hazardlib.gsim.kotha_2020 import KothaEtAl2020ESHM20
    >>> low = KothaEtAl2020ESHM20(sigma_mu_epsilon=-1.35563)
    >>> high = KothaEtAl2020ESHM20(sigma_mu_epsilon=1.35563)
    >>> get_central_key(low) == get_central_key(high)
    True
    >>> print(get_central_key(
    ...     KothaEtAl2020ESHM20(c3_epsilon=1.732051)))
    [KothaEtAl2020ESHM20]
    c3_epsilon = 1.732051
    """
    apply_adj = getattr(type(gsim), 'apply_adj', None)
    if apply_adj is None:
        return None
    exclusions = (*adjustment_options(apply_adj),
                  *getattr(gsim, 'central_key_exclusions', ()))
    if not getattr(gsim, 'share_central', True):
        return None
    options = tuple((name, value) for name, value in gsim.kwargs.items()
                    if name != 'weight' and name not in exclusions)
    options = dict(options)
    name = type(gsim).__name__
    return dump_gsim_toml({name: fix_toml(options, basedir=None)})
