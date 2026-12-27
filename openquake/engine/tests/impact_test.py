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

import os
import pathlib
import unittest
from unittest.mock import patch, Mock, MagicMock, ANY
import pytest
import numpy
import pandas
from openquake.qa_tests_data.scenario_risk import case_shakemap
from openquake.commonlib import datastore
from openquake.calculators.base import run_calc, expose_outputs
from openquake.calculators.views import text_table
from openquake.calculators.checkers import check, assert_close
from openquake.calculators.export import export
from openquake.calculators.extract import extract
from openquake.calculators.postrisk import make_impact_reports
from openquake.calculators.postrisk.impact_report_status import (
    GENERATED, SKIPPED, FAILED, read_report_status, complete_reports)
from openquake.calculators.country_impact_report_builder import (
    SYMBOL_FONT, _interval_markup, _symbol_font_path)
from openquake.engine import impact

cd = pathlib.Path(__file__).parent
aac = numpy.testing.assert_allclose


def strip(fname):
    bname = os.path.basename(fname)
    name, ext = bname.rsplit('_', 1)
    return name + '.' + ext.rsplit('.')[1]


def check_export_job_zip(dstore):
    fnames = export(('job', 'zip'), dstore)
    assert [strip(f) for f in fnames] == [
        'job.ini',
        'exposure.xml',
        'rupture.csv',
        'gsim_logic_tree.xml',
        'affectedpop_vulnerability.xml',
        'area_vulnerability.xml',
        'contents_vulnerability.xml',
        'embodied_carbon_vulnerability.xml',
        'injured_vulnerability.xml',
        'number_vulnerability.xml',
        'occupants_vulnerability.xml',
        'residents_vulnerability.xml',
        'structural_vulnerability.xml',
        'taxonomy_mapping.csv',
        'sites.csv',
        'assetcol.csv']

    # there is no gmfs_file, since this is a test without shakemap
    return fnames


def compare(dstore1, dstore2):
    """
    Compare avg_losses and loss_by_event
    """
    ltypes = sorted(dstore1['avg_losses-stats'])
    df1 = dstore1.read_df('loss_by_event')
    df2 = dstore2.read_df('loss_by_event')
    aac(df1.to_numpy(), df2.to_numpy(), rtol=2e-2)

    for ltype in ltypes:
        avg1 = dstore1[f'avg_losses-stats/{ltype}'][:]
        avg2 = dstore2[f'avg_losses-stats/{ltype}'][:]
        for i in range(len(avg1)):
            aac(avg1[i], avg2[i], rtol=2e-2, atol=1e-3)


# sample the assets to keep the test fast; the aggrisk_tags.org references of
# impact1/2/3 were generated with this factor.  impact4 is not sampled since
# its assetcol matches the taxonomy mapping only for a few taxonomies, which
# the sampling would drop
SAMPLE_ASSETS = '.05'


# NB: the expected values are very much seed dependent: the ground motion
# fields are drawn with ses_seed (not random_seed), and with few ground motion
# fields the mean and the high quantiles of the losses are dominated by a few
# realizations. For instance, for impact3 changing only ses_seed moves the mean
# loss of ESP contents from 48k to 52k, 83k, 226k and 433k. Any change of the
# grid or of the sampling (for instance a change of projection) changes the
# random field, so the expected files must be regenerated with OQ_OVERWRITE=1
@pytest.mark.parametrize('n', [1, 2, 3, 4])
def test_impact(n):
    # NB: expecting exposure in oq-engine and not in mosaic_dir!
    factor = '1' if n == 4 else SAMPLE_ASSETS
    if not os.path.exists(expo := cd.parent.parent.parent / 'exposure.hdf5'):
        raise unittest.SkipTest(f'Missing {expo}')
    with patch.dict(os.environ, {'OQ_SAMPLE_ASSETS': factor}):
        calc, log = check(cd / f'impact{n}/job.ini', what='aggrisk_tags')
        with log:  # ensures clean worker shutdown for all n
            if n == 1:
                # test export_aggexp
                fnames = export(('aggexp_tags', 'csv'), calc.datastore)
                assert [strip(f) for f in fnames] == [
                    'aggexp_tags-ID_0.csv',
                    'aggexp_tags-ID_2.csv']

                # test export aggrisk-stats
                fnames = export(('aggrisk-stats', 'csv'), calc.datastore)
                assert [strip(f) for f in fnames] == [
                    'aggrisk-stats-ID_0.csv',
                    'aggrisk-stats-ID_2.csv']

                # test losses_by_site, where the site IDs of the assets
                # are site IDs of the grid, with gaps
                ds = calc.datastore
                sids = numpy.unique(ds['assetcol/array']['site_id'])
                assert sids.max() >= len(ds['sitecol'])
                df = extract(ds, 'losses_by_site')
                assert len(df) == len(sids)

                # [job.ini, exposure.xml, rupture.csv, ...]
                fnames = check_export_job_zip(calc.datastore)

                # repeat the calculation starting from job.zip unzipped;
                # the exported assets are already sampled, so OQ_SAMPLE_ASSETS
                # must not be applied again
                with patch.dict(os.environ):
                    os.environ.pop('OQ_SAMPLE_ASSETS', None)
                    calc2, log2 = check(fnames[0])
                with log2:
                    expose_outputs(calc.datastore)
                    expose_outputs(calc2.datastore)
                    compare(calc.datastore, calc2.datastore)


def test_impact5():
    # this is a case where there are no assets inside the MMI multipolygons
    if not os.path.exists(expo := cd.parent.parent.parent / 'exposure.hdf5'):
        raise unittest.SkipTest(f'Missing {expo}')

    # importing the exposure around Nepal and aggregating it
    calc, _log = check(cd / 'impact5/job.ini')
    calc.assetcol.array['lon'] = 64.22
    calc.assetcol.array['lat'] = 32.82
    inp = calc.oqparam.inputs
    df = calc.assetcol.get_mmi_values(calc.oqparam.aggregate_by,
                                      inp['mmi'], inp['exposure'][0])
    tt = text_table(df, ext='org')
    assert_close(tt, cd / 'impact5/exposure_by_mmi.org')


def test_impact_shakemap():
    # GMFs from a ShakeMap on a region grid: the stored sitecol must be
    # the reduced one, consistent with the gmf and asset site IDs; before
    # the fix the region grid was stored as complete sitecol and the
    # exported GMFs were associated to the first sites of the grid
    if not os.path.exists(expo := cd.parent.parent.parent / 'exposure.hdf5'):
        raise unittest.SkipTest(f'Missing {expo}')
    with patch.dict(os.environ, {'OQ_SAMPLE_ASSETS': SAMPLE_ASSETS}):
        calc = run_calc(cd / 'impact6/job.ini',
                        within_event_correlation_model='LothBaker2013',
                        correlation_strategy='circulant_embedding')
    dstore = calc.datastore
    assert dstore['correlation_strategy_used'][0] == b'circulant_embedding'
    sitecol = dstore['sitecol']
    assert 'complete' not in dstore.hdf5
    aac(sitecol.sids, numpy.arange(len(sitecol)))
    aac(numpy.unique(dstore['gmf_data/sid'][:]), sitecol.sids)
    aac(numpy.unique(dstore['assetcol/array']['site_id']), sitecol.sids)

    # the exported GMFs are on the sites of the exported sitemesh
    fnames = export(('gmf_data', 'csv'), dstore)
    try:
        [gmf_csv] = [f for f in fnames if 'gmf-data' in f]
        [mesh_csv] = [f for f in fnames if 'sitemesh' in f]
        gmf = pandas.read_csv(gmf_csv, comment='#')
        mesh = pandas.read_csv(mesh_csv, comment='#')
        assert len(mesh) == len(sitecol)
        col = 'custom_site_id' if 'custom_site_id' in mesh else 'site_id'
        assert set(gmf[col]) == set(mesh[col])
    finally:
        for fname in fnames:
            os.remove(fname)

    # emulate a datastore produced before the fix, with the sitecol
    # referring to a larger grid: the GMF export must be refused. The
    # legacy state is written directly in the HDF5 file, since storing it
    # through the datastore is refused by the consistency check of the
    # site collection (SiteCollection.check)
    calc_id = dstore.calc_id
    dstore.close()
    with datastore.read(calc_id, mode='r+') as ds:
        ds.hdf5['sitecol/sids'][:] += 1000
        with pytest.raises(ValueError, match='do not match the stored site'):
            export(('gmf_data', 'csv'), ds)


# NB: there is another test of export_job_zip in scenario_damage/case_22
def test_shakemap():
    cdir = os.path.dirname(case_shakemap.__file__)
    precalc = run_calc(os.path.join(cdir, 'pre-job.ini'))
    precalc.datastore.close()
    calc = run_calc(os.path.join(cdir, 'job.ini'),
                    hazard_calculation_id=precalc.datastore.calc_id)
    fnames = export(('job', 'zip'), calc.datastore)
    assert [strip(f) for f in fnames] == [
        'gmf-data.csv', 'job.ini', 'exposure.xml',
        'structural_vulnerability.xml', 'taxonomy_mapping.csv',
        'sites.csv', 'assetcol.csv']
    try:
        with open(fnames[1], encoding='utf8') as inp:
            job_ini = inp.read()
        assert 'shakemap_uri' not in job_ini
        assert 'mmi_file' not in job_ini
        assert 'rupture_file' not in job_ini
        run_calc(fnames[1])
    finally:
        # with open(fnames[1]) as f:
        #     print(f.read())
        for fname in fnames:
            os.remove(fname)


@pytest.mark.parametrize('kw, level, expected', [
    ({}, 1, (None, None)),  # the ShakeMap is used
    ({'nodal_plane': 'NP1'}, 2, (None, None)),  # the rupture is built
    ({'within_event_correlation_model': 'DuNing2021Interpolated',
      'between_event_correlation_model': 'NoCrossCorrelation',
      'nodal_plane': 'NP1'}, 2,
     ('DuNing2021Interpolated', 'NoCrossCorrelation'))])
def test_cli_correlation_models(kw, level, expected):
    # oq impact passes the chosen models, if any, to impact_validate, which
    # sets the defaults as for the web form
    err = {'status': 'failed', 'error_msg': 'stop'}
    with patch.object(impact, 'impact_validate',
                      return_value=(None, {}, {}, err)) as validate:
        impact.main_cmd('us6000t7zp', exposure_hdf5='exposure.hdf5',
                        callback=lambda *args, **kw: None, **kw)
    post, user = validate.call_args.args[:2]
    assert user.level == level
    assert (post['within_event_correlation_model'],
            post['between_event_correlation_model']) == expected


def test_cli_report_lines():
    # when the job succeeds, oq impact passes to the callback the outcome
    # of the country impact reports, as in the WebUI notification email;
    # the validation and the job are replaced by fakes
    lines = ['Country impact report generated for: ITA', '']
    job = MagicMock(calc_id=42)  # usable in a with statement
    callback = Mock()
    with patch.object(impact, 'impact_validate',
                      return_value=(None, {}, {}, None)), \
            patch.object(impact.engine, 'create_jobs', return_value=[job]), \
            patch.object(impact.engine, 'run_jobs'), \
            patch.object(impact, '_get_report_lines',
                         return_value=lines) as get_lines:
        impact.main_cmd('us6000t7zp', exposure_hdf5='exposure.hdf5',
                        callback=callback, make_impact_reports=True)
    get_lines.assert_called_once_with(42)
    callback.assert_called_once_with(42, ANY, exc=None, warnings=lines)
    # the reports are made as in the WebUI
    oqparams = callback.call_args.args[1]
    assert oqparams['postrisk_func'] == 'make_impact_reports.main'


# Consistency between the status of the country impact reports and the
# reports offered for download, when a report fails or is regenerated.
#
# The function under test is make_impact_reports._generate_reports, which
# 1. removes the reports of a previous generation;
# 2. calls _build_report_contexts to find the countries close to the
#    epicenter (this needs a complete impact calculation);
# 3. calls _make_country_report for each of those countries, which builds
#    and saves the report (this takes several seconds per country);
# 4. saves the status of each report, catching the errors of 2. and 3.
#
# To test 1. and 4. in a fraction of a second, the steps 2. and 3. are
# replaced by fakes with monkeypatch.setattr, which changes a function of
# the make_impact_reports module for the duration of a test only. Since
# _generate_reports looks up those functions in its module at call time,
# it calls the fakes instead of the real functions. The fakes write into a
# real datastore, as the real functions do.

NO_LOSSES = 'No losses estimated'


def _save_report(dstore, iso3, pdf=True, png=True):
    # Save a fake report as the CountryImpactReportBuilder does: first the
    # most affected regions, then the PDF and finally the PNG
    dstore[f'impact/{iso3}/most_affected_regions'] = b'regions'
    if pdf:
        dstore[f'impact/{iso3}/report_pdf'] = b'%PDF'
    if png:
        dstore[f'impact/{iso3}/report_png'] = b'PNG'


def _fake_country_report(iso3, dstore, oqparam, adm_level, ctx, cache):
    # Replace _make_country_report, with the same signature, simulating
    # the three possible outcomes: FRA is generated, CHE is skipped
    # because of no losses and ITA fails after saving the PDF and the PNG
    # of the first page (as when the rendering of the second page fails),
    # leaving a partial report in the datastore; the other arguments are
    # not used
    if iso3 == 'CHE':
        return SKIPPED, NO_LOSSES
    _save_report(dstore, iso3)
    if iso3 == 'ITA':
        raise RuntimeError('the second page cannot be rendered')
    return GENERATED, ''


@pytest.fixture
def dstore(tmp_path):
    # An empty datastore in a temporary file; _generate_reports reads the
    # oqparam and passes it to the fakes, which do not use it, so that any
    # value is fine
    with datastore.DataStore(str(tmp_path / 'calc.hdf5'), mode='w') as ds:
        ds['oqparam'] = numpy.zeros(1)
        yield ds


def _generate(dstore, monkeypatch, iso3_codes):
    # Run _generate_reports with the fakes, for the given countries; if
    # iso3_codes is None, simulate a failure in the preparation

    def build_contexts(dstore, oqparam, calc_id, threshold_deg):
        # Replace _build_report_contexts, with the same signature; the
        # real function returns the tuple (event context, report options,
        # losses, iso3 codes, time of the calculation), but only the iso3
        # codes are used by _generate_reports, the rest is passed to
        # _make_country_report, i.e. to the fake
        if iso3_codes is None:
            raise ValueError('the preparation failed')
        return None, None, None, iso3_codes, None

    # the original functions are restored at the end of the test
    monkeypatch.setattr(
        make_impact_reports, '_build_report_contexts', build_contexts)
    monkeypatch.setattr(
        make_impact_reports, '_make_country_report', _fake_country_report)
    make_impact_reports._generate_reports(
        dstore, adm_level=1, threshold_deg=None, calc_id=None)


def _status(dstore):
    # Return the stored status as a list of pairs (iso3, status)
    return [(st['iso3'], st['status']) for st in read_report_status(dstore)]


def test_failed_report_is_removed(dstore, monkeypatch):
    _generate(dstore, monkeypatch, ['FRA', 'ITA', 'CHE'])
    # the failure of ITA does not stop the generation of the other reports,
    # and its partial report is removed, so that only FRA is offered
    assert _status(dstore) == [
        ('FRA', GENERATED), ('ITA', FAILED), ('CHE', SKIPPED)]
    assert 'impact/ITA' not in dstore
    assert complete_reports(dstore) == ['FRA']


def test_regeneration_replaces_reports(dstore, monkeypatch):
    _save_report(dstore, 'DEU')  # made by a previous generation
    _generate(dstore, monkeypatch, ['FRA', 'CHE'])
    # DEU is not among the countries of the new generation, so that its
    # old report is not offered any more
    assert _status(dstore) == [('FRA', GENERATED), ('CHE', SKIPPED)]
    assert complete_reports(dstore) == ['FRA']


def _fail_delete(dstore, key):
    # Replace DataStore.__delitem__, to simulate a failure of the cleanup
    raise OSError(f'Could not delete {key}')


def test_failed_cleanup_hides_reports(dstore, monkeypatch):
    _save_report(dstore, 'CHE')  # made by a previous generation
    # the removal of the reports fails, while the status is saved, since
    # there is no previous status to delete
    monkeypatch.setattr(datastore.DataStore, '__delitem__', _fail_delete)
    _generate(dstore, monkeypatch, ['FRA', 'ITA', 'CHE'])
    assert _status(dstore) == [
        ('FRA', GENERATED), ('ITA', FAILED), ('CHE', SKIPPED)]
    # the old report of CHE and the partial report of ITA survive, with
    # the PDF and the PNG of the first page, but they are not offered,
    # since their status says that they were not generated
    assert 'impact/CHE/report_png' in dstore
    assert 'impact/ITA/report_png' in dstore
    assert complete_reports(dstore) == ['FRA']


def test_failed_preparation_removes_reports(dstore, monkeypatch):
    _save_report(dstore, 'DEU')  # made by a previous generation
    _generate(dstore, monkeypatch, None)
    # the status concerns all the countries (empty iso3) and says that the
    # generation failed, so that no report is offered, not even DEU
    assert _status(dstore) == [('', FAILED)]
    assert complete_reports(dstore) == []


def test_incomplete_old_reports_are_not_listed(dstore):
    # reports left by older engines, where a failure was not cleaned up
    _save_report(dstore, 'FRA')
    _save_report(dstore, 'ITA', png=False)
    _save_report(dstore, 'CHE', pdf=False, png=False)
    assert complete_reports(dstore) == ['FRA']


def test_report_interval_symbols():
    # the intervals of the map legend written next to the regions with the
    # highest number of fatalities in the country impact reports use
    # NotoSans, which lacks "≤": it is written with the symbol font
    assert _interval_markup('≤ 1') == (
        f'<font name="NotoSans">(<font name="{SYMBOL_FONT}">≤</font> 1)'
        '</font>')
    assert _interval_markup('> 100') == (
        '<font name="NotoSans">(&gt; 100)</font>')
    # the symbol font, distributed with matplotlib, has the "≤"; reportlab
    # is installed only with the requirements of the impact mode
    ttfonts = pytest.importorskip('reportlab.pdfbase.ttfonts')
    font = ttfonts.TTFont(SYMBOL_FONT, str(_symbol_font_path()))
    assert ord('≤') in font.face.charToGlyph
