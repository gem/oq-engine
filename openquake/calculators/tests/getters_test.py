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

from types import SimpleNamespace

import numpy
import pytest
from openquake.baselib.performance import Monitor
from openquake.commonlib.datastore import DataStore
from openquake.commonlib.oqvalidation import OqParam
from openquake.hazardlib import logictree
from openquake.hazardlib.map_array import rates_dt
from openquake.calculators import classical, getters


@pytest.mark.parametrize('fastmean', [False, True])
def test_empty_hazard_chunk(tmp_path, fastmean):
    oq = OqParam(calculation_mode='classical', concurrent_tasks='4',
                 intensity_measure_types_and_levels='{"PGA": [.1, .2]}',
                 investigation_time='1', poes='.1', mean='true',
                 use_rates='true', inputs={'job_ini': '<in-memory>'},
                 individual_rlzs='false' if fastmean else 'true')
    rates = numpy.array([(0, 0, 0, .2), (0, 1, 0, .1),
                         (2, 0, 0, .4), (2, 1, 0, .3)], rates_dt)
    with DataStore(str(tmp_path / 'rates.hdf5')) as dstore:
        dstore['oqparam'] = oq
        dstore['full_lt'] = logictree.FullLogicTree.fake().init()
        dstore['sitecol/sids'] = numpy.uint32([0, 2])
        classical._store(rates, 2, dstore.hdf5)
        populated, empty = getters.map_getters(dstore)
        assert populated.sids.tolist() == [0, 2]
        assert empty.sids.tolist() == []
        for getter in (populated, empty):
            assert getter.init().shape == (getter.N, 2, 1)
            assert getter.init() is getter.array
            if fastmean:
                result = classical.fast_mean(getter)
            else:
                result = classical.postclassical(
                    getter, oq.hazard_stats(), True, None, Monitor())
            for maps in result.values():
                for pmap in maps:
                    assert pmap.array.shape[0] == getter.N
            numpy.testing.assert_allclose(
                result['hcurves-stats'][0].array[:, 0],
                -numpy.expm1(-getter.array[:, :, 0]), rtol=1E-6)
        assert empty.sid2idx == {}


# Regression test for the mean hazard curve from postclassical when a PoE
# saturates to 1.0, which happens for integrated rates above ~37.4 (then
# 1 - exp(-r) is 1.0 in floating point). Realization 1 (weight 0.01) has
# rate 50 at PGA=0.1, which saturates, and rate 1 at PGA=0.2; realization
# 2 (weight 0.99) has zero rates. With use_rates the mean is computed
# directly from the rates: 0.39 at PGA=0.1. A round trip through PoEs
# (PoE -> rate -> mean -> PoE) would turn the saturated PoE into rate 100
# and give 0.63 there. Without use_rates the PoEs are averaged: 0.01 at
# PGA=0.1. The two averages differ, and the gap grows with the rates.
# Rate space must not be used with amplification, which acts on PoEs. The
# poes[0, 0] == 1. assertion checks that the saturation is reached, so the
# test cannot pass without exercising it. The realization curves must match
# get_hcurve.
@pytest.mark.parametrize('use_rates', [False, True])
def test_postclassical_mean_rates_vs_poes(use_rates):
    oq = OqParam(calculation_mode='classical',
                 intensity_measure_types_and_levels='{"PGA": [.1, .2]}',
                 investigation_time='50', mean='true',
                 use_rates=str(use_rates).lower(),
                 inputs={'job_ini': '<in-memory>'})
    getter = getters.MapGetter([], 0, [numpy.uint32([0]), numpy.uint32([1])],
                               numpy.uint32([0]), 2, oq)
    getter.init()[0] = [[50., 0.], [1., 0.]]
    weights = numpy.array([[.01], [.99]])
    getter.wgets = [SimpleNamespace(weights=weights)]
    rates = getter.get_rates(0)
    poes = getter.get_hcurve(0)
    assert poes[0, 0] == 1.
    numpy.testing.assert_array_equal(rates, [[50., 0.], [1., 0.]])
    result = classical.postclassical(
        getter, oq.hazard_stats(), True, None, Monitor())
    if use_rates:
        expected = -numpy.expm1(-(rates @ weights[:, 0]))
    else:
        expected = poes @ weights[:, 0]
    numpy.testing.assert_allclose(
        result['hcurves-stats'][0].array[0, 0], expected, rtol=1E-6)
    numpy.testing.assert_allclose(
        result['hcurves-rlzs'][0].array[0, 0], poes[:, 0], rtol=1E-6)
