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

"""Helpers for serializing GSIM options to TOML."""

import os
import pathlib

import numpy
import toml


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
