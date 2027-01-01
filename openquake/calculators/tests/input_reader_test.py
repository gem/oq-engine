# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2026 GEM Foundation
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
"""
Tests for the InputReader, without running any calculation
"""
import os
from types import SimpleNamespace

import numpy
import pandas
import pytest

from openquake.baselib.performance import Monitor
from openquake.hazardlib import InvalidFile
from openquake.commonlib import readinput
from openquake.commonlib.datastore import DataStore
from openquake.calculators.input_reader import (
    InputReader, check_amplification, check_consequences, check_num_sites,
    read_amplifier)
from openquake.qa_tests_data.scenario_damage import case_1
from openquake.qa_tests_data.logictree import case_26

JOB_INI = os.path.join(os.path.dirname(case_1.__file__), 'job_risk.ini')


# build a reader on a new datastore; the parameters override the job.ini
def _reader(tmp_path, name='calc', parent=(), **params):
    oq = readinput.get_oqparam(JOB_INI)
    vars(oq).update(params)
    dstore = DataStore(str(tmp_path / f'{name}.hdf5'), mode='w')
    dstore.parent = parent
    dstore['oqparam'] = oq
    return InputReader(oq, dstore, readinput.get_crmodel(oq), Monitor)


# remove the exposure from the input files
def _no_exposure(reader):
    del reader.oqparam.inputs['exposure']
    return reader


def test_exposure(tmp_path):
    # the sites and the assets are read from the files and stored
    reader = _reader(tmp_path)
    with reader.datastore as dstore:
        assert reader.read() is reader
        assert len(reader.sitecol) and len(reader.assetcol)
        assert set(reader.assetcol['site_id']) <= set(reader.sitecol.sids)
        numpy.testing.assert_equal(
            dstore['assetcol'].array, reader.assetcol.array)
        numpy.testing.assert_equal(dstore['sitecol'].sids, reader.sitecol.sids)
        assert len(reader.crmodel.tmap_df)  # set by _map_taxonomies
        # the missing inputs are None
        assert reader.policy_df is None
        assert reader.treaty_df is None
        assert reader.interdep_df is None


def test_missing_exposure(tmp_path):
    # a risk calculation cannot run without an exposure
    reader = _no_exposure(_reader(tmp_path))
    with reader.datastore:
        with pytest.raises(InvalidFile, match='missing exposure'):
            reader.read()
        assert reader.assetcol is None
        assert len(reader.sitecol)  # read before the error


# With no region the child takes all the assets of the parent; with a region
# around the first site it takes only the assets there
@pytest.mark.parametrize('with_region', [False, True])
def test_reuse_exposure(tmp_path, monkeypatch, with_region):
    parent = _reader(tmp_path, 'parent')
    with parent.datastore as pstore:
        parent.read()
        sites = parent.sitecol
        assert len(sites) > 1
        monkeypatch.setattr(
            'openquake.calculators.input_reader.read_parent_sitecol',
            lambda oq, dstore: sites)
        region = None
        if with_region:
            lon, lat = sites.lons[0], sites.lats[0]
            region = 'POLYGON((%s))' % ', '.join(
                f'{lon + dx} {lat + dy}' for dx, dy in [
                    (-.01, -.01), (.01, -.01), (.01, .01), (-.01, .01),
                    (-.01, -.01)])
        child = _no_exposure(_reader(
            tmp_path, 'child', pstore, region=region,
            hazard_calculation_id=1))
        with child.datastore as cstore:
            child._reuse_exposure()
            stored = 'assetcol' in cstore.hdf5
    if with_region:
        ok = parent.assetcol['site_id'] == sites.sids[0]
        assert 0 < ok.sum() < len(ok)
        numpy.testing.assert_equal(child.sitecol.sids, sites.sids[:1])
        numpy.testing.assert_equal(
            child.assetcol['id'], parent.assetcol['id'][ok])
    else:
        numpy.testing.assert_equal(child.sitecol.sids, sites.sids)
        numpy.testing.assert_equal(
            child.assetcol['id'], parent.assetcol['id'])
    assert stored == with_region  # stored in the child only if reduced


def test_check_amplification():
    sitecol = SimpleNamespace(ampcode=numpy.array([b'A', b'B']))
    check_amplification(pandas.DataFrame({'x': [1, 2]}, [b'A', b'B']), sitecol)
    # with a single function the codes are not needed
    check_amplification(pandas.DataFrame({'x': [1]}, [b'C']), sitecol)
    with pytest.raises(ValueError, match='missing amplification functions: B'):
        check_amplification(
            pandas.DataFrame({'x': [1, 2]}, [b'A', b'C']), sitecol)


def test_read_amplifier():
    # there is an amplifier only if there are amplification functions
    oq = readinput.get_oqparam(JOB_INI)
    assert read_amplifier(oq, None) is None

    oq = readinput.get_oqparam(
        os.path.join(os.path.dirname(case_26.__file__), 'job.ini'))
    amp_lt = read_amplifier(oq, readinput.get_site_collection(oq))
    num_rlzs = readinput.get_full_lt(oq).get_num_paths()
    assert len(amp_lt.amplifiers) == amp_lt.get_num_paths()
    assert len(amp_lt.rlz_ampl_ord) == num_rlzs


def test_check_num_sites():
    oq = SimpleNamespace(
        calculation_mode='event_based', within_event_correlation_model='JB',
        correlation_strategy='cholesky_decomposition',
        max_sites_correl=2, max_sites_disagg=1, inputs={'job_ini': 'job.ini'})
    check_num_sites(oq, [0, 1])
    with pytest.raises(ValueError, match='with 3 sites'):
        check_num_sites(oq, [0, 1, 2])
    oq.correlation_strategy = 'circulant_embedding'
    model = SimpleNamespace(SUPPORTS_CIRCULANT_EMBEDDING=False)
    oq.get_within_event_correlation_model = lambda: model
    with pytest.raises(ValueError, match='with 3 sites'):
        check_num_sites(oq, [0, 1, 2])
    model.SUPPORTS_CIRCULANT_EMBEDDING = True
    check_num_sites(oq, [0, 1, 2])
    oq.calculation_mode = 'disaggregation'
    with pytest.raises(ValueError, match='max_sites_disagg=2 in job.ini'):
        check_num_sites(oq, [0, 1])


def test_check_consequences():
    # the consequence `homeless` requires the residents
    oq = SimpleNamespace(inputs={'exposure': ['exposure.xml']})
    crmodel = SimpleNamespace(get_consequences=lambda: ['homeless'])
    ok, bad = [SimpleNamespace(array=numpy.zeros(1, [(name, float)]))
               for name in ('value-residents', 'value-number')]
    check_consequences(oq, ok, crmodel)
    with pytest.raises(InvalidFile, match='exposure.xml: Missing'):
        check_consequences(oq, bad, crmodel)
    crmodel.get_consequences = lambda: ['losses']
    check_consequences(oq, bad, crmodel)
