# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2015-2025 GEM Foundation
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
# Runs without Django and without the database, e.g. with
#   python -m pytest -p no:django openquake/server/papers/tests
import os

from openquake.server.papers import base


def _job_dict(inputs, hazard_only):
    # the arguments are the same of get_job_dict, in the same order
    return base.get_job_dict(
        inputs.BASE, 1234, inputs.FNAME, inputs.GMM_LT, inputs.SITE_MODEL,
        inputs.IMTS_RISK, inputs.INTEGRATION_DISTANCE, inputs.TRUNCATION,
        inputs.NGMFS, inputs.EXPOSURE, inputs.MAPPING, inputs.FRAGILITY,
        inputs.CONSEQUENCE, hazard_only, 'alice')


def test_inputs():
    inputs = base.get_inputs('/papers', 42)
    root = os.path.abspath(os.path.join('/papers', 'Earthquake_Scenarios'))
    assert inputs.BASE == root
    assert inputs.INTEGRATION_DISTANCE == 42
    assert inputs.FNAME.startswith(os.path.join(root, 'Hypothetical_Events'))
    assert inputs.HAZARD_ONLY is False


def test_default_inputs():
    inputs = base.get_inputs()
    assert inputs.BASE == os.path.join(
        base.DEFAULT_BASEPATH, 'Earthquake_Scenarios')
    assert inputs.INTEGRATION_DISTANCE == base.DEFAULT_INTEGRATION_DISTANCE


def test_risk_job():
    inputs = base.get_inputs('/papers', 42)
    job_dict = _job_dict(inputs, hazard_only=False)
    assert job_dict['calculation_mode'] == 'scenario_damage'
    assert job_dict['number_of_ground_motion_fields'] == '250'
    assert job_dict['truncation_level'] == '3'
    assert job_dict['base_path'] == os.path.join(
        inputs.BASE, 'Hypothetical_Events')
    assert job_dict['description'] == 'rupture_id = 1234'
    assert 'exposure' in job_dict['inputs']
    assert 'quantiles' in job_dict
    assert 'asset_hazard_distance' in job_dict


def test_hazard_only_job():
    inputs = base.get_inputs('/papers', 42)
    job_dict = _job_dict(inputs, hazard_only=True)
    assert job_dict['calculation_mode'] == 'scenario'
    assert job_dict['number_of_ground_motion_fields'] == '1'
    assert job_dict['truncation_level'] == '0'
    for key in ['exposure', 'taxonomy_mapping', 'fragility', 'consequence']:
        assert key not in job_dict['inputs']
    assert 'quantiles' not in job_dict
    assert 'asset_hazard_distance' not in job_dict
    assert 'between_event_correlation_model' not in job_dict
