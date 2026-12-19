# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2015-2026 GEM Foundation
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

import os
import shutil
import tempfile
from types import SimpleNamespace

import numpy
import pandas
from openquake.baselib.general import gettemp
from openquake.commonlib.datastore import DataStore
from openquake.hazardlib import InvalidFile, site
from openquake.hazardlib.gsim_lt import InvalidLogicTree
from openquake.risklib import asset, scientific
from openquake.calculators import gmf_io
from openquake.calculators.exposure_agg import save_agg_values
from openquake.calculators.shakemap import _store_shakemap_sites
from openquake.calculators.tests import CalculatorTestCase, strip_calc_id
from openquake.calculators.views import view, text_table
from openquake.calculators.export import export
from openquake.calculators.extract import extract
from openquake.qa_tests_data.scenario_risk import (
    case_1, case_2, case_2d, case_1g, case_1h, case_3, case_4, case_5,
    case_6a, case_7, case_8, case_9, case_10, case_11, case_12, case_13,
    occupants, case_master, case_shakemap, case_shapefile, reinsurance,
    conditioned)


aac = numpy.testing.assert_allclose


def tot_loss(dstore):
    return dstore.read_df('aggrisk').loss.sum() / 2


# ShakeMap can discard sites, so the assets on them are removed and the
# remaining site IDs are renumbered: the aggregated values stored before the
# remapping must be recomputed, otherwise they would still include asset 'a'.
# agg_values has one row for the total followed by one row per key, so after
# the remapping both rows are the value 200 of asset 'b' alone
def test_shakemap_remap_updates_aggregations(tmp_path):
    grid = site.SiteCollection.from_points([0, 1], [0, 0])
    data = numpy.array(
        [(b'a', 0, 0, 100), (b'b', 1, 1, 200)],
        [('id', 'S1'), ('ordinal', 'u4'), ('site_id', 'u4'),
         ('value-structural', 'f4')])
    exp = SimpleNamespace(assets=data, occupancy_periods=[],
                          tagcol=asset.TagCollection(['taxonomy']))
    oq = SimpleNamespace(aggregate_by=[['id']], loss_types=['structural'])
    assets = asset.AssetCollection(exp, grid, None, oq.aggregate_by)
    path = str(tmp_path / 'shakemap.hdf5')
    with DataStore(path, mode='w') as dstore:
        calc = SimpleNamespace(datastore=dstore, oqparam=oq)
        save_agg_values(dstore, assets, oq.loss_types, oq.aggregate_by)
        _store_shakemap_sites(calc, grid.filtered([1]), assets)
        numpy.testing.assert_equal(dstore['agg_keys'][:], [b'b'])
        numpy.testing.assert_equal(dstore['agg_values']['structural'],
                                   [200, 200])


class ScenarioRiskTestCase(CalculatorTestCase):

    def test_case_1(self):
        out = self.run_calc(case_1.__file__, 'job_risk.ini', exports='csv')
        [fname] = out['aggrisk', 'csv']
        self.assertEqualFiles('expected/agg.csv', fname)

        # check the exported GMFs
        [fname, sitefile] = export(('gmf_data', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/gmf-FromFile.csv', fname)
        self.assertEqualFiles('expected/sites.csv', sitefile)

        [fname] = export(('risk_by_event', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/risk_by_event.csv', fname)

    def test_case_2(self):
        out = self.run_calc(case_2.__file__, 'job_risk.ini', exports='csv')
        [fname] = out['aggrisk', 'csv']
        self.assertEqualFiles('expected/agg.csv', fname)

    def test_case_2d(self):
        # time_event not specified in job_h.ini but specified in job_r.ini
        out = self.run_calc(case_2d.__file__, 'job_h.ini,job_r.ini',
                            exports='csv')
        # this is also a case with a single site but an exposure grid,
        # to test a corner case
        [fname] = out['avg_losses-rlzs', 'csv']
        self.assertEqualFiles(
            'expected/losses_by_asset.csv', fname, delta=1E-5)

        # test agglosses
        tot = extract(self.calc.datastore, 'agg_losses/occupants')
        aac(tot.array, [0.033761], atol=2E-5)

        # test agglosses with *
        tbl = extract(self.calc.datastore, 'agg_losses/occupants?taxonomy=*')
        self.assertEqual(tbl.array.shape, (1, 1))  # 1 taxonomy, 1 rlz

    def test_case_3(self):
        # a4 has a missing cost
        out = self.run_calc(case_3.__file__, 'job.ini', exports='csv')

        [fname] = out['avg_losses-rlzs', 'csv']
        self.assertEqualFiles('expected/asset-loss.csv', fname, delta=5E-6)

        [fname] = out['aggrisk', 'csv']
        self.assertEqualFiles('expected/agg_loss.csv', fname, delta=5E-6)

    def test_case_4(self):
        # this test is sensitive to the ordering of the epsilons
        out = self.run_calc(case_4.__file__, 'job.ini', exports='csv')
        fname = gettemp(text_table(view('totlosses', self.calc.datastore)))
        self.assertEqualFiles('expected/totlosses.txt', fname)

        [fname] = out['aggrisk', 'csv']
        self.assertEqualFiles('expected/agglosses.csv', fname, delta=1E-5)

    def test_occupants(self):
        out = self.run_calc(occupants.__file__, 'job_haz.ini,job_risk.ini',
                            exports='csv')
        [fname] = out['avg_losses-rlzs', 'csv']
        self.assertEqualFiles('expected/asset-loss.csv', fname)

        [fname] = out['aggrisk', 'csv']
        self.assertEqualFiles('expected/agg_loss.csv', fname, delta=1E-5)

    def test_case_5(self):
        # case with site model and 11 sites filled out of 17
        out = self.run_calc(case_5.__file__, 'job.ini', exports='csv')
        [fname] = out['avg_losses-rlzs', 'csv']
        self.assertEqualFiles('expected/losses_by_asset.csv', fname,
                              delta=2E-5)

        # TODO: check pandas
        # df = self.calc.datastore.read_df('avg_losses-rlzs', 'asset_id')
        # self.assertEqual(list(df.columns), ['rlz', 'loss_type', 'value'])

    def test_case_6a(self):
        # case with two gsims
        self.run_calc(case_6a.__file__, 'job_haz.ini,job_risk.ini',
                      exports='csv')
        [f] = export(('aggrisk', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/aggrisk.csv', f, delta=5E-5)

        # testing the totlosses view
        dstore = self.calc.datastore
        fname = gettemp(text_table(view('totlosses', dstore)))
        self.assertEqualFiles('expected/totlosses.txt', fname, delta=5E-5)

        # testing portfolio_losses
        fname = gettemp(view('portfolio_losses', dstore))
        self.assertEqualFiles('expected/portfolio_losses.txt', fname,
                              delta=5E-5)

        # two equal gsims
        with self.assertRaises(InvalidLogicTree):
            self.run_calc(case_6a.__file__, 'job_haz.ini',
                          gsim_logic_tree_file='wrong_gmpe_logic_tree.xml')

    def test_case_1g(self):
        out = self.run_calc(case_1g.__file__, 'job_haz.ini,job_risk.ini',
                            exports='csv')
        [_tot, fname] = out['aggrisk', 'csv']
        self.assertEqualFiles('expected/agg-gsimltp_@.csv', fname)

    def test_case_1h(self):
        # this is a case with 2 assets spawning 2 tasks
        out = self.run_calc(case_1h.__file__, 'job.ini', exports='csv')
        [fname] = out['avg_losses-rlzs', 'csv']
        self.assertEqualFiles('expected/losses_by_asset.csv', fname)

        # with a single task
        out = self.run_calc(case_1h.__file__, 'job.ini', exports='csv',
                            concurrent_tasks='0')
        [fname] = out['avg_losses-rlzs', 'csv']
        self.assertEqualFiles('expected/losses_by_asset.csv', fname)

    def test_case_master(self):
        # a case with two GSIMs
        self.run_calc(case_master.__file__, 'job.ini', exports='npz')

        # check realizations
        [fname] = export(('realizations', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/realizations.csv', fname)

        # check aggrisk
        [fname] = export(('aggrisk', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/aggrisk.csv', fname)

        # extract losses by taxonomy
        extract(self.calc.datastore, 'agg_losses/structural?'
                'taxonomy=*').array  # shape (T, R) = (3, 2)

        # extract agglosses with a * and a selection
        obj = extract(self.calc.datastore, 'agg_losses/structural?'
                      'state=*&cresta=0.11')
        self.assertEqual(obj.selected, [b'state=*', b'cresta=0.11'])
        self.assertEqual(obj.tags, [b'state=01'])
        # from avg_losses-stats with two quantiles
        aac(obj.array, [[2368.6128, 2280.863, 2561.6628]], atol=.02)

        # check portfolio_loss
        fname = gettemp(view('portfolio_loss', self.calc.datastore))
        # sensitive to shapely version
        self.assertEqualFiles('expected/portfolio_loss.txt', fname, delta=1E-3)

        # losses_by_site
        df = extract(self.calc.datastore, 'losses_by_site')
        fname = gettemp(text_table(df, ext='org'))
        self.assertEqualFiles('expected/losses_by_site.org', fname, delta=1E-3)

        # losses_by_location
        df = extract(self.calc.datastore, 'losses_by_location')
        fname = gettemp(text_table(df, ext='org'))
        self.assertEqualFiles('expected/losses_by_location.org',
                              fname, delta=1E-3)

        # exposure_by_location
        df = extract(self.calc.datastore, 'exposure_by_location')
        fname = gettemp(text_table(df, ext='org'))
        self.assertEqualFiles('expected/exposure_by_location.org',
                              fname, delta=1E-3)

    def test_collapse_gsim_logic_tree(self):
        self.run_calc(case_master.__file__, 'job.ini',
                      collapse_gsim_logic_tree='bs1')
        fname = gettemp(view('portfolio_loss', self.calc.datastore))
        self.assertEqualFiles(
            'expected/portfolio_loss2.txt', fname, delta=1E-5)

    def test_case_7(self):
        # check independence from concurrent_tasks
        self.run_calc(case_7.__file__, 'job.ini', concurrent_tasks='10')
        tot10 = tot_loss(self.calc.datastore)
        self.run_calc(case_7.__file__, 'job.ini', concurrent_tasks='20')
        tot20 = tot_loss(self.calc.datastore)
        aac(tot10, tot20, atol=.0001)  # must be around 230.0107

        # check aggregate_by site_id
        [_tot, fname] = export(('aggrisk', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/agglosses.csv', fname)

        # the site_id tags must label the assets of the same site
        assetcol = self.calc.datastore['assetcol']
        for tag, aids in assetcol.get_aids_by_tag().items():
            if tag.startswith('site_id='):
                sids = set(assetcol.array['site_id'][list(aids)])
                self.assertEqual(sids, {int(tag[len('site_id='):])})

    def test_case_8(self):
        # a complex scenario_risk from GMFs where the hazard sites are
        # not in the asset locations
        self.run_calc(case_8.__file__, 'job.ini')

        # the gmf_data exported failed in the past, since this is a
        # tricky case with filtered sitecol and autogenerated custom_site_id
        export(('gmf_data', 'csv'), self.calc.datastore)
        dstore = self.calc.datastore
        sites = dstore['sitecol']
        imt = next(iter(dstore['oqparam'].all_imts()))
        avg = extract(dstore, f'avg_gmf?imt={imt}&filter_zeros=0')
        aac(avg.lon, sites.lons)
        aac(getattr(avg, imt), dstore['avg_gmf'][0, :, 0][sites.sids])

        [_tot, fname] = export(('aggrisk', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/agglosses.csv', fname)

        agglosses = extract(self.calc.datastore, 'agg_losses/structural')
        aac(agglosses.array, [1159325.6])

        # make sure the fullreport can be extracted
        view('fullreport', self.calc.datastore)

    def test_gmf_hdf5_roundtrip(self):
        # case_8 has a grid where only some sites are active, so the site
        # collection is a filtered subset of the complete grid, and the
        # GMF site IDs refer to the complete grid
        self.run_calc(case_8.__file__, 'job.ini')
        dstore = self.calc.datastore
        sitecol = dstore['sitecol']
        grid = sitecol.complete
        assert len(grid) > len(sitecol)
        expected = dstore.read_df('gmf_data')
        oq = dstore['oqparam']
        [fname] = export(('gmf_data', 'hdf5'), dstore)
        oq.inputs['gmfs'] = [fname]
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, 'imported.hdf5')
            with DataStore(path, mode='w') as imported:
                # importing the exported file must keep the GMFs attached to
                # the same grid sites: the rows of the complete grid used by
                # the GMFs are the same as in the original calculation, and
                # the GMF table is identical
                gmf_io.import_gmfs_hdf5(imported, oq)
                sid = expected.sid.to_numpy()
                actual_grid = imported['sitecol'].complete.array
                numpy.testing.assert_array_equal(actual_grid[sid],
                                                 grid.array[sid])
                pandas.testing.assert_frame_equal(
                    imported.read_df('gmf_data'), expected)

        # Rerun from the exported GMFs with a single override_vs30 value: it
        # must be applied to the whole grid, without changing the active
        # site IDs or coordinates, and the GMFs must stay the same
        relpath = os.path.relpath(fname, os.path.dirname(case_8.__file__))
        self.run_calc(case_8.__file__, 'job.ini', gmfs_file=relpath,
                      override_vs30='500')
        sites = self.calc.datastore['sitecol']
        numpy.testing.assert_equal(sites.sids, sitecol.sids)
        aac(sites.lons, sitecol.lons)
        aac(sites.complete.vs30, 500)
        pandas.testing.assert_frame_equal(
            self.calc.datastore.read_df('gmf_data'), expected)

    def test_case_9(self):
        # scenario_risk from GMFs with intensity_measure_types
        self.run_calc(case_9.__file__, 'job.ini')
        [fname] = export(('aggrisk', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/aggrisk.csv', fname)
        [_, fname] = export(('exposure', 'zip'), self.calc.datastore)
        self.assertEqualFiles('expected/assetcol.csv', fname)

    def test_case_10(self):
        # missing occupants in the exposure
        with self.assertRaises(InvalidFile):
            self.run_calc(case_10.__file__, 'job.ini')

    def test_case_11(self):
        out = self.run_calc(
            case_11.__file__,  'job.ini', exports='csv')
        [fname] = out[('aggrisk', 'csv')]
        self.assertEqualFiles('expected/aggrisk-_443.csv', fname)
        [fname] = out[('avg_losses-rlzs', 'csv')]
        self.assertEqualFiles(
            'expected/avg_losses-rlz-000_443.csv', fname)
        [_, fname] = export(('exposure', 'zip'), self.calc.datastore)
        self.assertEqualFiles('expected/assetcol.csv', fname)

    def test_occupants_avg_only(self):
        # An exposure with only average occupancy still produces losses.
        with tempfile.TemporaryDirectory() as tmp:
            shutil.copytree(os.path.dirname(case_11.__file__), tmp,
                            dirs_exist_ok=True)
            xml = os.path.join(tmp, 'exposure_model.xml')
            with open(xml, encoding='utf-8') as f:
                text = f.read().replace('day night transit', 'avg')
            with open(xml, 'w', encoding='utf-8') as f:
                f.write(text)
            csv = os.path.join(tmp, 'exposure.csv')
            df = pandas.read_csv(csv).drop(columns=['day', 'transit'])
            df.rename(columns={'night': 'occupants_avg'}).to_csv(
                csv, index=False)
            self.run_calc(tmp, 'job.ini')
        oq = self.calc.datastore['oqparam']
        self.assertEqual(oq.time_events, [])
        self.assertIn('occupants_avg', oq.loss_types)
        df = self.calc.datastore.read_df('aggrisk')
        loss = df.loc[df.loss_id == scientific.LOSSID['occupants_avg'],
                      'loss']
        aac(loss, [90.])

    def test_occupants_minimum_loss(self):
        # The average and each period use the occupants threshold.
        self.run_calc(case_11.__file__, 'job.ini',
                      minimum_asset_loss="{'occupants': 70}")
        df = self.calc.datastore.read_df('aggrisk')
        lids = set(df.loss_id)
        self.assertIn(scientific.LOSSID['occupants_night'], lids)
        self.assertNotIn(scientific.LOSSID['occupants_avg'], lids)
        self.assertNotIn(scientific.LOSSID['occupants_day'], lids)
        self.assertNotIn(scientific.LOSSID['occupants_transit'], lids)

    def test_case_12(self):
        # testing affected, injured
        out = self.run_calc(case_12.__file__,  'job.ini', exports='csv')
        for fname in out[('aggrisk', 'csv')]:
            self.assertEqualFiles(
                'expected/%s' % strip_calc_id(fname), fname,
                make_comparable=lambda _header, lines:
                [lines[0]] + sorted(lines[1:]))
        [fname] = out[('avg_losses-rlzs', 'csv')]
        self.assertEqualFiles('expected/avg_losses.csv', fname)

        fnames = export(('aggrisk-stats', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/aggrisk-stats-ID1.csv', fnames[0])
        self.assertEqualFiles('expected/aggrisk-stats-OCCUPANCY.csv', fnames[1])

    def test_case_12_grid(self):
        # rupture_dict with a grid and a site model: the complete site
        # collection must be associated to the site model too, otherwise
        # the GMFs are computed with the default site parameters
        self.run_calc(case_12.__file__, 'job_grid.ini')
        sitecol = self.calc.datastore['sitecol']
        assert sitecol is not sitecol.complete
        assert 'complete' not in self.calc.datastore  # stored in sitecol
        complete = sitecol.complete.array[sitecol.sids]
        for name in sitecol.array.dtype.names:
            arr = sitecol.array[name]
            nan = arr.dtype.kind == 'f'
            assert numpy.array_equal(arr, complete[name], equal_nan=nan), name
        [fname] = export(('avg_losses-rlzs', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/avg_losses_grid.csv', fname)

    def test_case_13(self):
        # testing Youd gsim, with primary IMT LSD
        out = self.run_calc(case_13.__file__,  'job.ini', exports='csv')
        for fname in out[('aggrisk', 'csv')]:
            self.assertEqualFiles(
                'expected/%s' % strip_calc_id(fname), fname)
        [fname] = out[('avg_losses-rlzs', 'csv')]
        self.assertEqualFiles('expected/avg_losses.csv', fname)

        # check aggregation by MACRO_TAXONOMY, avg_losses_by
        df = extract(self.calc.datastore, 'avg_losses_by/MACRO_TAXONOMY')
        assert list(df.MACRO_TAXONOMY) == ['CR+CIP/NONRES']

        [f1, f2] = out[('avg_losses_by', 'csv')]
        self.assertEqualFiles('expected/avg_losses_by_macro.csv', f1)
        self.assertEqualFiles('expected/avg_losses_by_taxo.csv', f2)

    def test_case_shakemap(self):
        self.run_calc(case_shakemap.__file__, 'pre-job.ini')
        self.run_calc(case_shakemap.__file__, 'job.ini',
                      hazard_calculation_id=str(self.calc.datastore.calc_id))
        sitecol = self.calc.datastore['sitecol']
        self.assertEqual(len(sitecol), 6)
        gmfdict = dict(extract(self.calc.datastore, 'gmf_data'))
        gmfa = gmfdict['rlz-000']
        self.assertEqual(gmfa.shape, (6,))
        self.assertEqual(
            gmfa.dtype.names,
            ('custom_site_id', 'lon', 'lat',
             'PGA', 'PGV', 'SA(0.3)', 'SA(1.0)',
             'AllstadtEtAl2022Landslides_LsProb',
             'AllstadtEtAl2022Landslides_LSE',
             'AllstadtEtAl2022Liquefaction_LiqProb',
             'AllstadtEtAl2022Liquefaction_LiqOccur',
             'AllstadtEtAl2022Liquefaction_LSE'))

        [fname] = export(('aggrisk', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/agglosses.csv', fname)

        [fname] = export(('realizations', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/realizations.csv', fname)

        # exposure_by_lse
        for secondary_peril in ['liquefaction', 'landslide']:
            df = extract(self.calc.datastore,
                         f'exposure_by_lse?secondary_peril={secondary_peril}')
            fname = gettemp(text_table(df, ext='org'))
            self.assertEqualFiles(
                f'expected/exposure_by_{secondary_peril}_lse.org',
                fname, delta=1E-3)

        [gmf_data_file, _site_mesh_file] = export(
            ('gmf_data', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/gmf_data.csv', gmf_data_file)

    def test_case_shapefile(self):
        self.run_calc(case_shapefile.__file__, 'prepare_job.ini')
        pre_id = str(self.calc.datastore.calc_id)
        self.run_calc(case_shapefile.__file__, 'job.ini',
                      hazard_calculation_id=pre_id)
        sitecol = self.calc.datastore['sitecol']
        self.assertEqual(len(sitecol), 7)
        gmfdict = dict(extract(self.calc.datastore, 'gmf_data'))
        gmfa = gmfdict['rlz-000']
        self.assertEqual(gmfa.shape, (7,))
        self.assertEqual(gmfa.dtype.names,
                         ('custom_site_id', 'lon', 'lat', 'MMI'))
        [fname] = export(('aggrisk', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/agglosses.csv', fname)

        [fname] = export(('realizations', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/realizations.csv', fname)

        # also test case if shapefiles are together in a zip file
        self.run_calc(case_shapefile.__file__, 'job_zipped.ini',
                      hazard_calculation_id=pre_id)
        [fname] = export(('realizations', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/realizations.csv', fname)

    def test_reinsurance(self):
        self.run_calc(reinsurance.__file__, 'job.ini')
        [fname] = export(('reinsurance-avg_portfolio', 'csv'),
                         self.calc.datastore)
        self.assertEqualFiles('expected/reinsurance-avg_portfolio.csv',
                              fname, delta=1E-5)

    def test_conditioned_stations(self):
        self.run_calc(conditioned.__file__, 'job.ini', concurrent_tasks='8')
        [fname] = export(('aggrisk', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/aggrisk.csv', fname, delta=1E-5)

        # NB: avg_gmf is platform dependent (i.e. AMD !+ intel)
        #[fname] = export(('avg_gmf', 'csv'), self.calc.datastore)
        #self.assertEqualFiles('expected/avg_gmf.csv', fname,
        #                      ignore_gsd_fields, delta=1E-5)

    def test_aggregate_quantiles(self):
        # the portfolio quantiles must be computed from the total losses
        # of each GMF (weighted by gmm_weight / num_gmfs), not by summing
        # the quantiles of the individual taxonomies
        self.run_calc(case_master.__file__, 'job.ini',
                      aggregate_by='taxonomy', quantiles='0.05 0.5 0.95')
        dstore = self.calc.datastore
        K = len(dstore['agg_keys'])  # id of the portfolio total
        aq = dstore.read_df('aggrisk_quantiles')
        ev = dstore['events'][:]
        weights = dstore['weights'][:]
        num_events = numpy.bincount(ev['rlz_id'], minlength=len(weights))
        ws = weights[ev['rlz_id']] / num_events[ev['rlz_id']]
        rbe = dstore.read_df('risk_by_event', 'agg_id', dict(agg_id=K))
        for loss_id in range(5):
            df = rbe[rbe.loss_id == loss_id].groupby('event_id').loss.sum()
            # events without losses contribute zero
            losses = numpy.zeros(len(ev))
            losses[ev['id'].searchsorted(df.index.to_numpy())] = df.to_numpy()
            expected = numpy.quantile(
                losses, [0.05, 0.5, 0.95], weights=ws, method='inverted_cdf')
            [row] = aq[(aq.agg_id == K) & (aq.loss_id == loss_id)].values
            aac(row[2:], expected, rtol=1E-5)
