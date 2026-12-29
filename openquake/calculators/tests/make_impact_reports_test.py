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
from unittest import mock

from openquake.commonlib import logs
from openquake.calculators.postrisk import make_impact_reports


def test_job_not_completed_by_reports():
    # the job must not be marked as complete before exposing the outputs,
    # otherwise the clients polling the status do not find them
    dic = dict(description='impact reports', calculation_mode='custom')
    with logs.init(dic) as job:
        before = job.get_job().status
        with mock.patch.object(
                make_impact_reports, '_generate_reports') as generate:
            make_impact_reports.main(SimpleNamespace(calc_id=job.calc_id))
        generate.assert_called_once()
        assert job.get_job().status == before != 'complete'
    assert job.get_job().status == 'complete'
