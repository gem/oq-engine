# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2024-2025, GEM Foundation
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
Master script for running an impact analysis
"""
import sys
import os
import getpass
import logging
from openquake.baselib import sap, config, performance
from openquake.commonlib import datastore
from openquake.calculators.postrisk.impact_report_status import (
    read_report_status, relevant_report_status, format_report_status)
from openquake.hazardlib import valid
from openquake.hazardlib.shakemap.parsers import User
from openquake.hazardlib.shakemap.validate import (
    ImpactParam, IMPACT_FORM_DEFAULTS, IMPACT_IMTS, impact_validate)
from openquake.engine import engine

CDIR = os.path.dirname(__file__)  # openquake/engine


def trivial_callback(
        job_id, params, job_owner_email=None, outputs_uri=None, exc=None,
        warnings=None, email_file_path=None):
    if exc:
        logging.error('', exc_info=True)
        sys.exit('There was an error: %s' % exc)
    print('Finished job(s) %d correctly. Params: %s' % (job_id, params))
    for warning in warnings or []:
        print(warning)


def _get_report_lines(calc_id):
    # Return the lines describing the outcome of the country impact reports,
    # to be added to the notification email, or None if there are none
    try:
        with datastore.read(calc_id) as ds:
            lines = format_report_status(
                relevant_report_status(read_report_status(ds)))
    except Exception:
        logging.error('Could not read the status of the impact reports',
                      exc_info=True)
        return None
    if not lines:
        return None
    return [*lines, '']


def main_web(allparams, jobctxs,
             job_owner_email=None, outputs_uri=None,
             callback=trivial_callback, email_file_path=None):
    """
    This script is meant to be called from the WebUI
    """
    for params, job in zip(allparams, jobctxs):
        try:
            engine.run_jobs([job])
        except Exception as exc:
            callback(job.calc_id, params, job_owner_email,
                     outputs_uri, exc=exc, email_file_path=email_file_path)
        else:  # success
            callback(job.calc_id, params, job_owner_email, outputs_uri,
                     warnings=_get_report_lines(job.calc_id),
                     email_file_path=email_file_path)


def main_cmd(usgs_id, rupture_file=None,
             callback=trivial_callback, *,
             shakemap_version=None, nodal_plane=None, time_event='day',
             maximum_distance='', mosaic_model=None, trt=None,
             truncation_level='',
             number_of_ground_motion_fields='10', asset_hazard_distance='15',
             ses_seed='42', local_timestamp='',
             exposure_hdf5=None,
             aggregate_exposure=False,
             station_data_file=None,
             maximum_distance_stations='',
             msr='WC1994', approach='use_shakemap_from_usgs',
             loglevel='warn',
             make_impact_reports=False,
             mmi_file=ImpactParam.mmi_file,
             description=ImpactParam.description,
             notes=ImpactParam.notes,
             region_grid_spacing=IMPACT_FORM_DEFAULTS['region_grid_spacing'],
             within_event_correlation_model=None,
             between_event_correlation_model=None,
             userlevel=1):  # with userlevel=1 use shakemap, else rupture
    """
    This script is meant to be called from the command-line
    """
    # NB: ugly hack to pass exposure_hdf5 to impact_validate
    if exposure_hdf5 is None:
        assert config.directory.mosaic_dir
        exposure_hdf5 = os.path.join(config.directory.mosaic_dir,
                                     'exposure.hdf5')
    ImpactParam.exposure_hdf5 = exposure_hdf5

    loc = locals().copy()
    fields = set(ImpactParam.__dataclass_fields__) - {
        'rupture_dict', 'rupture_file', 'station_data_file'}
    # fields not in the signature (i.e. calculation_mode) keep the defaults
    post = {f: loc[f] for f in fields if f in loc}
    post['usgs_id'] = usgs_id
    if shakemap_version is not None:
        post['shakemap_version'] = shakemap_version
    post['msr'] = msr
    post['approach'] = approach
    if nodal_plane:
        if nodal_plane not in ('NP1', 'NP2'):
            callback(None, post, exc='nodal_plane must be NP1 or NP2')
            return
        post['nodal_plane'] = nodal_plane
        approach = 'build_rup_from_usgs'
        post['approach'] = approach
        userlevel = 2
    monitor = performance.Monitor()
    _rup, rupdic, oqparams, err = impact_validate(
        post, User(level=userlevel), rupture_file, station_data_file, monitor)
    if err:  # then oqparams is None
        callback(None, oqparams, exc=err)
        return
    if aggregate_exposure:
        oqparams['aggregate_exposure'] = 'true'
    if approach == 'use_shakemap_from_usgs':
        oqparams['secondary_perils'] = (
            'AllstadtEtAl2022Landslides, AllstadtEtAl2022Liquefaction')
        oqparams['intensity_measure_types'] = IMPACT_IMTS['shakemap']
    if make_impact_reports:  # as in the WebUI
        oqparams['postrisk_func'] = 'make_impact_reports.main'

    # in  testing mode create new job contexts
    [job] = engine.create_jobs([oqparams], loglevel, None,
                               getpass.getuser(), None)
    with job:
        # store performance info about the download/validate phase
        monitor.log_data()
    try:
        engine.run_jobs([job])
    except Exception as exc:
        callback(job.calc_id, oqparams, exc=exc)
    else:
        # the outcome of the country impact reports, if requested, is
        # passed as in the notification email sent by the WebUI
        callback(job.calc_id, oqparams, exc=None,
                 warnings=_get_report_lines(job.calc_id))


main_cmd.usgs_id = 'ShakeMap ID'  # i.e. us6000m0xl
main_cmd.rupture_file = 'XML file with the rupture model (optional)'
main_cmd.rupture_dict = 'Used by the command `oq mosaic impact`'
main_cmd.callback = ''
main_cmd.shakemap_version = 'Id of the chosen shakemap version'
main_cmd.nodal_plane = 'USGS nodal plane to use: NP1 or NP2'
main_cmd.time_event = (
    'Time of the event used in the reports (day, night or transit)')
main_cmd.maximum_distance = (
    'Maximum distance in km (by default it depends on the magnitude)')
main_cmd.mosaic_model = 'Mosaic model 3-characters code (optional)'
main_cmd.trt = 'Tectonic region type'
main_cmd.truncation_level = (
    'Truncation level (by default it depends on the magnitude)')
main_cmd.number_of_ground_motion_fields = 'Number of ground motion fields'
main_cmd.asset_hazard_distance = 'Asset hazard distance'
main_cmd.ses_seed = 'SES seed'
main_cmd.local_timestamp = 'Local timestamp of the event (optional)'
main_cmd.exposure_hdf5 = ('File containing the exposure, site model '
                          'and vulnerability functions')
# the boolean options are converted, otherwise any string given in the
# command line (including "false") would be considered true
main_cmd.aggregate_exposure = dict(
    help='Aggregate the exposure by site, taxonomy', type=valid.boolean)
main_cmd.station_data_file = 'CSV file with the station data'
main_cmd.maximum_distance_stations = 'Maximum distance from stations in km'
main_cmd.msr = 'Magnitude scaling relationship'
main_cmd.approach = 'For instance use_shakemap_from_usgs'
main_cmd.loglevel = 'Log level'
main_cmd.make_impact_reports = dict(
    help='Make two-page report for each involved country',
    type=valid.boolean)
main_cmd.within_event_correlation_model = (
    'Within-event correlation model (LothBaker2013 for ShakeMaps, '
    'DuNing2021Interpolated for ruptures by default)')
main_cmd.between_event_correlation_model = (
    'Between-event correlation model (by default '
    'AbrahamsonEtAl2014BetweenEvent)')
main_cmd.userlevel = 'User level'
main = main_cmd


if __name__ == '__main__':
    sap.run(main_cmd)
