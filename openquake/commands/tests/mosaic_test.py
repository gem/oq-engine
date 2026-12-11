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

import sys
from unittest.mock import Mock
import numpy
import pytest
from openquake.baselib import sap
from openquake.commands import mosaic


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


def _run_from_command_line(argv):
    # parse the command line as oq does, then call run_site
    kw = vars(sap.parser(mosaic.main).parse_args(['run_site'] + argv))
    kw.pop('_func')
    with pytest.raises(InterruptedError):
        mosaic.run_site(**kw)


SITES_WITH_VS30 = 'ID,Longitude,Latitude,vs30\nJPN-a,140,36,300\nJPN-b,141,37,500\n'


def test_vs30_column_is_used_without_option(tmp_path, monkeypatch):
    sites = tmp_path / 'sites.csv'
    sites.write_text(SITES_WITH_VS30)
    get_params = _mock_run_site(monkeypatch, ['JPN', 'JPN'])
    _run_from_command_line([str(sites), str(tmp_path)])
    # one job for each vs30 value of the file
    vs30s = sorted(c.args[0]['vs30'] for c in get_params.call_args_list)
    assert vs30s == ['300', '500']


def test_vs30_option_overrides_vs30_column(tmp_path, monkeypatch):
    sites = tmp_path / 'sites.csv'
    sites.write_text(SITES_WITH_VS30)
    get_params = _mock_run_site(monkeypatch, ['JPN', 'JPN'])
    _run_from_command_line(
        [str(sites), str(tmp_path), '--vs30', '260,365,530'])
    # the vs30 values of the file are ignored: one job for both sites
    get_params.assert_called_once()
    dic = get_params.call_args.args[0]
    assert dic['vs30'] == '260 365 530'
    assert dic['siteid'] == 'JPN-a JPN-b'


def test_vs30_multiple_values_for_lonlat(tmp_path, monkeypatch):
    get_params = _mock_run_site(monkeypatch, ['JPN'])
    with pytest.raises(InterruptedError):
        mosaic.run_site('140,36:141,37', str(tmp_path), vs30='260,365,530')
    get_params.assert_called_once()
    dic = get_params.call_args.args[0]
    assert dic['vs30'] == '260 365 530'
    assert dic['sites'] == '140 36,141 37'
