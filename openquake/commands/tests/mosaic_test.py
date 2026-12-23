# Copyright (C) 2026 GEM Foundation
#
# OpenQuake is free software: you can redistribute it and/or modify it
# under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# OpenQuake is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with OpenQuake. If not, see <http://www.gnu.org/licenses/>.

import os
import sys
import json
from unittest.mock import Mock, MagicMock
import numpy
import pytest
from openquake.baselib import sap
from openquake.calculators.views import asce_fix
from openquake.commands import mosaic
from openquake.qa_tests_data import mosaic as mosaic_data

MOSAIC_DATA = os.path.dirname(mosaic_data.__file__)


@pytest.mark.parametrize('model', ['IDN', 'IID', 'JPN', 'JPA', 'TWN', 'TEM'])
def test_run_site_model_aliases(tmp_path, monkeypatch, model):
    # Legacy boundary codes must reach job creation with their paths intact.
    sites = tmp_path / 'sites.csv'
    sites.write_text('ID,Longitude,Latitude\n%s-site,1,2\n' % model)
    monkeypatch.setattr(mosaic.readinput, 'read_mosaic_df', lambda _: None)
    monkeypatch.setattr(mosaic, 'geolocate', lambda *_: numpy.array([model]))
    get_params = Mock(return_value={})
    monkeypatch.setattr(mosaic, 'get_params_from', get_params)
    # Stop before executing hazard calculations; inspect the prepared jobs.
    create_jobs = Mock(side_effect=InterruptedError)
    monkeypatch.setattr(mosaic.engine, 'create_jobs', create_jobs)
    monkeypatch.delenv('OQ_ONLY_MODELS', raising=False)
    monkeypatch.delenv('OQ_EXCLUDE_MODELS', raising=False)
    monkeypatch.setattr(mosaic.logging.root, 'handlers', [])
    with pytest.raises(InterruptedError):
        mosaic.from_file(str(sites), str(tmp_path), str(tmp_path / 'asce'),
                         None, 'ASCE7-16', 760)
    get_params.assert_called_once()
    assert get_params.call_args.args[1] == str(tmp_path)
    [params] = create_jobs.call_args.args[0]
    assert params['export_dir'] == str(tmp_path / 'asce' / model)
    assert get_params.call_args.args[0]['siteid'] == model + '-site'


def _mock_run_site(monkeypatch, models):
    # run_site stops before executing hazard calculations
    monkeypatch.setitem(sys.modules, 'rtgmpy', Mock())
    monkeypatch.setattr(mosaic.readinput, 'read_mosaic_df', lambda _: None)
    monkeypatch.setattr(mosaic, 'geolocate', lambda *_: numpy.array(models))
    get_params = Mock(return_value={})
    monkeypatch.setattr(mosaic, 'get_params_from', get_params)
    create_jobs = Mock(side_effect=InterruptedError)
    monkeypatch.setattr(mosaic.engine, 'create_jobs', create_jobs)
    monkeypatch.delenv('OQ_ONLY_MODELS', raising=False)
    monkeypatch.delenv('OQ_EXCLUDE_MODELS', raising=False)
    monkeypatch.setattr(mosaic.logging.root, 'handlers', [])
    return get_params


def _run_from_command_line(argv, exc=InterruptedError):
    # parse the command line as oq does, then call run_site
    kw = vars(sap.parser(mosaic.main).parse_args(['run_site'] + argv))
    kw.pop('_func')
    with pytest.raises(exc):
        mosaic.run_site(**kw)


SITES_JPN_VS30 = ('ID,Longitude,Latitude,vs30\n'
                  'JPN-a,140,36,300\nJPN-b,141,37,500\n')
SITES_TWO_MODELS_VS30 = ('ID,Longitude,Latitude,vs30\n'
                         'JPN-a,140,36,300\nCCA-b,-85,10,500\n')


def test_vs30_column_is_used_without_option(tmp_path, monkeypatch):
    sites = tmp_path / 'sites.csv'
    sites.write_text(SITES_TWO_MODELS_VS30)
    get_params = _mock_run_site(monkeypatch, ['JPN', 'CCA'])
    _run_from_command_line([str(sites), str(tmp_path)])
    # one job for each model, with the vs30 value of its site
    vs30s = sorted(c.args[0]['vs30'] for c in get_params.call_args_list)
    assert vs30s == ['300', '500']


def test_vs30_option_overrides_vs30_column(tmp_path, monkeypatch):
    sites = tmp_path / 'sites.csv'
    sites.write_text(SITES_JPN_VS30)
    get_params = _mock_run_site(monkeypatch, ['JPN', 'JPN'])
    _run_from_command_line(
        [str(sites), str(tmp_path), '--vs30', '260,365,530'])
    # the vs30 values of the file are ignored: one job for both sites
    get_params.assert_called_once()
    dic = get_params.call_args.args[0]
    assert dic['vs30'] == '260 365 530'
    assert dic['siteid'] == 'JPN-a JPN-b'


def test_several_vs30_values_for_one_model_are_logged(tmp_path, monkeypatch):
    sites = tmp_path / 'sites.csv'
    sites.write_text(SITES_JPN_VS30)
    get_params = _mock_run_site(monkeypatch, ['JPN', 'JPN'])
    info = Mock()
    monkeypatch.setattr(mosaic.logging, 'info', info)
    with pytest.raises(InterruptedError):  # the jobs are created
        mosaic.from_file(str(sites), str(tmp_path), str(tmp_path / 'asce'),
                         None, 'ASCE7-16', None)
    assert get_params.call_count == 2  # one job for each vs30 value
    assert 'summary ASCE tables show only one' in info.call_args.args[0]


def test_no_asce_results_is_an_error(tmp_path, monkeypatch):
    sites = tmp_path / 'sites.csv'
    sites.write_text('ID,Longitude,Latitude\nJPN-a,140,36\n')
    _mock_run_site(monkeypatch, ['JPN'])
    monkeypatch.setattr(mosaic.engine, 'create_jobs',
                        Mock(return_value=[Mock(calc_id=1)]))
    monkeypatch.setattr(mosaic.engine, 'run_jobs', Mock())
    monkeypatch.setattr(
        mosaic.logs, 'dbcmd',
        lambda name, *args: (Mock(id=1, description='JPN')
                             if name == 'get_job' else []))
    monkeypatch.setattr(mosaic.datastore, 'read',
                        Mock(return_value=MagicMock()))
    monkeypatch.setattr(mosaic.views, 'view', Mock(side_effect=KeyError))
    with pytest.raises(SystemExit, match='No ASCE results'):
        mosaic.from_file(str(sites), str(tmp_path), str(tmp_path / 'asce'),
                         None, 'ASCE7-16', None)


def test_impact_results_are_reset_between_calls(tmp_path, monkeypatch):
    monkeypatch.setitem(mosaic.config.directory, 'mosaic_dir', str(tmp_path))

    def fake_main_cmd(usgs_id, rupture_file, callback, **kw):
        if usgs_id == 'X1':
            callback(1, {}, Exception('boom'))
        else:
            # as the real main_cmd does when the job succeeds
            callback(2, {}, exc=None, warnings=None)
    monkeypatch.setattr(mosaic, 'main_cmd', fake_main_cmd)
    exposure = str(tmp_path / 'exposure.hdf5')
    first = tmp_path / 'first.csv'
    first.write_text('usgs_id\nX1\n')
    with pytest.raises(SystemExit, match='1 error'):
        mosaic.impact(exposure, rupfname=str(first))
    second = tmp_path / 'second.csv'
    second.write_text('usgs_id\nX2\n')
    mosaic.impact(exposure, rupfname=str(second))  # no errors this time
    # the results are those of the second call only
    assert mosaic.impact_res['res_list'] == [(2, '', '')]


def test_sample_rups_restores_the_environment(monkeypatch):
    monkeypatch.setitem(mosaic.config.directory, 'mosaic_dir', MOSAIC_DATA)
    monkeypatch.delenv('OQ_SAMPLE_SITES', raising=False)
    monkeypatch.setattr(mosaic.engine, 'create_jobs',
                        Mock(side_effect=InterruptedError))
    monkeypatch.setattr(mosaic.logging.root, 'handlers', [])
    with pytest.raises(InterruptedError):
        mosaic.sample_rups('CCA', gmfs=True)
    assert 'OQ_SAMPLE_SITES' not in os.environ


def test_asce_fix_uses_the_custom_site_id():
    asce = json.dumps({'PGA': 0.5, 'custom_site_id': 'CCA1'}).encode()
    assert asce_fix(asce, 'SITE0')['custom_site_id'] == 'CCA1'
    # records without custom_site_id keep the name from the description
    asce = json.dumps({'PGA': 0.5}).encode()
    assert asce_fix(asce, 'SITE0')['custom_site_id'] == 'SITE0'
