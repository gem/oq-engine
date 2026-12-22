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
import sys
import numpy
import pytest
from numpy.testing import assert_almost_equal as aae
from openquake.qa_tests_data.scenario import (
    case_1, case_2, case_3, case_4, case_5, case_6, case_7, case_8,
    case_9, case_10, case_11, case_12, case_13, case_14, case_15, case_16,
    case_17, case_18, case_19, case_20, case_21, case_22, case_23, case_24,
    case_26, case_27, case_28, case_29, case_30, case_31, case_32, case_33,
    case_34, case_35, case_36, case_37)
from openquake.baselib import hdf5
from openquake.baselib.general import gettemp
from openquake.commonlib import readinput, gmf_io
from openquake.commonlib.datastore import DataStore
from openquake.hazardlib import InvalidFile, nrml, site
from openquake.hazardlib.site import SiteCollection
from openquake.calculators import base, getters
from openquake.calculators.export import export
from openquake.calculators.extract import extract
from openquake.calculators.views import text_table, view
from openquake.calculators.tests import CalculatorTestCase, ignore_gsd_fields


def count_close(gmf_value, gmvs_site_one, gmvs_site_two, delta=0.1):
    """
    Count the number of pairs of gmf values
    within the specified range.
    See https://bugs.launchpad.net/openquake/+bug/1097646
    attached Scenario Hazard script.
    """
    lower_bound = gmf_value - delta / 2.
    upper_bound = gmf_value + delta / 2.
    return sum((lower_bound <= v1 <= upper_bound) and
               (lower_bound <= v2 <= upper_bound)
               for v1, v2 in zip(gmvs_site_one, gmvs_site_two))


def test_merge_gmf_site_ids(tmp_path):
    paths = []
    inputs = [
        ([0, 1], [0], [0]),
        ([1, 2, 3, 4], [0, 1, 2, 3, 0], [0, 0, 0, 0, 1]),
        ([4, 5, 6], [0, 1, 2], [0, 0, 0])]
    for i, (lons, sids, eids) in enumerate(inputs):
        sites = SiteCollection.from_points(lons, numpy.zeros(len(lons)))
        sites.ensure_custom_site_id(8)
        path = str(tmp_path / f'sites-{i}.hdf5')
        paths.append(path)
        with hdf5.File(path, 'w') as h5:
            h5['sitecol'] = sites.filtered(numpy.unique(sids))
            h5.create_df(
                'gmf_data',
                [('sid', numpy.array(sids, 'u4')),
                 ('eid', numpy.array(eids, 'u4')),
                 ('PGA', (10 * i + sites.lons[sids]).astype('f4') / 100)],
                num_events=max(eids) + 1, imts='PGA', effective_time=0,
                investigation_time=0)

    job_ini = os.path.join(os.path.dirname(case_33.__file__), 'job1.ini')
    oq = readinput.get_oqparam(job_ini)
    oq.inputs['gmfs'] = paths
    with hdf5.File(str(tmp_path / 'merged.hdf5'), 'w') as merged:
        gmf_io.import_gmfs_hdf5(merged, oq)
        df = merged.read_df('gmf_data')
        aae(df.eid, [0, 1, 1, 1, 1, 2, 3, 3])
        aae(merged['sitecol'].lons[df.sid], [0, 1, 2, 3, 4, 1, 5, 6])
        aae(df.PGA, [.0, .11, .12, .13, .14, .11, .25, .26])


# A child calculation inherits the GMFs and the station data of its parent,
# whose site IDs refer to the complete grid of the parent (3 sites here). The
# child uses only the site 0 of the grid: check_site_ids must accept IDs in
# the grid and raise for IDs outside it. The GMF IDs are checked only when the
# GMFs are imported from a file, i.e. when 'gmfs' is among the inputs
def test_check_inherited_site_ids(tmp_path):
    grid = SiteCollection.from_points([1, 2, 3], [0, 0, 0])
    parent = DataStore(str(tmp_path / 'parent.hdf5'), mode='w')
    child = DataStore(str(tmp_path / 'child.hdf5'), mode='w')
    job_ini = os.path.join(os.path.dirname(case_33.__file__), 'job1.ini')
    with parent, child:
        child.parent = parent
        # the site IDs of the GMFs are checked only for imported GMFs
        oq = readinput.get_oqparam(job_ini)
        oq.inputs['gmfs'] = ['gmfs.hdf5']
        parent['oqparam'] = oq
        parent['sitecol'] = grid
        child['sitecol'] = grid.filtered([0])
        parent['gmf_data/sid'] = numpy.array([2], dtype='u4')
        parent['station_data/site_id'] = numpy.array([2], dtype='u4')
        base.check_site_ids(child)
        parent.hdf5['station_data/site_id'][0] = 3
        with pytest.raises(ValueError, match='station_data/site_id'):
            base.check_site_ids(child)
        parent.hdf5['station_data/site_id'][0] = 2
        parent.hdf5['gmf_data/sid'][0] = 3
        with pytest.raises(ValueError, match='gmf_data/sid'):
            base.check_site_ids(child)


# write a GMF file as done by older versions of the engine, with the active
# sites in `sitecol` and, for calculation files, the complete ones in
# `complete`; the active sites have gaps in the site IDs
def _write_legacy_gmfs(path, sites, active, with_complete):
    with hdf5.File(path, 'w') as h5:
        for key, sc in [('sitecol', active), ('complete', sites)]:
            if key == 'complete' and not with_complete:
                continue
            names = sc.array.dtype.names
            for name in names:
                h5[f'{key}/{name}'] = sc.array[name]
            h5.save_attrs(key, {'__pdcolumns__': ' '.join(names)},
                          __pyclass__=hdf5.cls2dotname(SiteCollection))
        h5.create_df(
            'gmf_data',
            [('sid', numpy.array([1, 3, 3], 'u4')),
             ('eid', numpy.array([0, 0, 1], 'u4')),
             ('PGA', numpy.array([.1, .3, .4], 'f4'))],
            num_events=2, imts='PGA', effective_time=0, investigation_time=0)


def test_import_legacy_gmfs(tmp_path):
    sites = SiteCollection.from_points([0, 1, 2, 3], numpy.zeros(4))
    active = sites.filtered([1, 3])
    job_ini = os.path.join(os.path.dirname(case_33.__file__), 'job1.ini')
    for with_complete in (False, True):
        path = str(tmp_path / f'legacy-{with_complete}.hdf5')
        _write_legacy_gmfs(path, sites, active, with_complete)
        oq = readinput.get_oqparam(job_ini)
        oq.inputs['gmfs'] = [path]
        with hdf5.File(str(tmp_path / 'imported.hdf5'), 'w') as h5:
            gmf_io.import_gmfs_hdf5(h5, oq)
            sitecol = h5['sitecol']
            df = h5.read_df('gmf_data')
        if with_complete:  # the GMFs refer to the complete site IDs
            aae(sitecol.complete.lons, [0, 1, 2, 3])
            aae(df.sid, [1, 3, 3])
        else:  # the sites without a complete collection are renumbered
            aae(sitecol.complete.lons, [1, 3])
            aae(df.sid, [0, 1, 1])
        aae(sitecol.complete.lons[df.sid], [1, 3, 3])
        aae(df.PGA, [.1, .3, .4])


@pytest.mark.parametrize(('imt', 'eid', 'error'), [
    ('gmv_SA(0.3)', 1, 'needs PGA which is missing'),
    ('gmv_PGA', 2, 'event IDs must be consecutive'),
])
def test_invalid_csv_gmfs(tmp_path, imt, eid, error):
    path = tmp_path / 'gmfs.csv'
    path.write_text(f'site_id,event_id,{imt}\n0,0,0.1\n0,{eid},0.2\n',
                    encoding='utf-8')
    ini = os.path.join(os.path.dirname(case_33.__file__), 'job1.ini')
    oq = readinput.get_oqparam(ini)
    oq.inputs['gmfs'] = [str(path)]
    oq.hazard_imtls = {'PGA': [0.]}
    sites = SiteCollection.from_points([0.], [0.])
    with hdf5.File(str(tmp_path / 'gmfs.hdf5'), 'w') as h5:
        with pytest.raises(ValueError, match=error):
            gmf_io.import_gmfs_csv(h5, oq, sites)
        assert 'events' not in h5
        assert 'gmf_data' not in h5


def test_merge_gmfs_with_sparse_event_ids(tmp_path):
    files = []
    for i, eids in enumerate(([0, 4], [0, 2])):
        path = str(tmp_path / f'relevant-{i}.hdf5')
        files.append(path)
        sites = site.SiteCollection.from_points([float(i)], [0.])
        sites.ensure_custom_site_id(8)
        with hdf5.File(path, 'w') as h5:
            h5['sitecol'] = sites
            h5.create_df(
                'gmf_data', [('sid', numpy.zeros(2, 'u4')),
                             ('eid', numpy.array(eids, 'u4')),
                             ('PGA', numpy.array([.1, .2], 'f4'))],
                num_events=2, imts='PGA', effective_time=0,
                investigation_time=0)
    ini = os.path.join(os.path.dirname(case_33.__file__), 'job1.ini')
    oq = readinput.get_oqparam(ini)
    oq.inputs['gmfs'] = files
    with hdf5.File(str(tmp_path / 'merged.hdf5'), 'w') as h5:
        gmf_io.import_gmfs_hdf5(h5, oq)
        aae(h5['gmf_data/eid'][:], [0, 1, 2, 3])
        aae(h5['events']['id'], [0, 1, 2, 3])


class ScenarioTestCase(CalculatorTestCase):

    def frequencies(self, case, fst_value, snd_value):
        self.execute(case.__file__, 'job.ini')
        df = self.calc.datastore.read_df('gmf_data', 'sid')
        gmvs0 = df.loc[0]['PGA'].to_numpy()
        gmvs1 = df.loc[1]['PGA'].to_numpy()
        realizations = float(self.calc.oqparam.number_of_ground_motion_fields)
        gmvs_within_range_fst = count_close(fst_value, gmvs0, gmvs1)
        gmvs_within_range_snd = count_close(snd_value, gmvs0, gmvs1)
        return (gmvs_within_range_fst / realizations,
                gmvs_within_range_snd / realizations)

    def medians(self, case):
        self.execute(case.__file__, 'job.ini')
        df = self.calc.datastore.read_df('gmf_data', 'sid')
        median = {imt: [] for imt in self.calc.oqparam.imtls}
        for imt in self.calc.oqparam.imtls:
            for sid in self.calc.sitecol.sids:
                gmvs = df.loc[sid][imt].to_numpy()
                median[imt].append(numpy.median(gmvs))
        return median

    def test_case_1(self):
        # 2 out of 3 sites filtered out by maximum_distance=5.0
        out = self.run_calc(case_1.__file__, 'job.ini', exports='csv')
        self.assertEqualFiles(
            'BooreAtkinson2008_gmf.csv', out['gmf_data', 'csv'][0])

    def test_case_2(self):
        medians = self.medians(case_2)['PGA']
        aae(medians, [0.37412136, 0.19021782, 0.1365383], decimal=2)

    def test_case_2_bis(self):
        # consider 2 different error situations

        with self.assertRaises(InvalidFile) as ctx:
            self.run_calc(case_2.__file__, 'job.ini', gsim='')
        self.assertIn('Missing gsim or gsim_logic_tree_file',
                      str(ctx.exception))

        with self.assertRaises(InvalidFile) as ctx:
            self.run_calc(case_2.__file__, 'job_wrong.ini')
        self.assertIn('missing gsim or gsim_logic_tree_file',
                      str(ctx.exception))

    def test_case_3(self):
        medians_dict = self.medians(case_3)
        medians_pga = medians_dict['PGA']
        medians_sa = medians_dict['SA(0.1)']
        aae(medians_pga, [0.48155582, 0.21123045, 0.14484586], decimal=2)
        aae(medians_sa, [0.92, 0.41, 0.27], decimal=2)

    def test_case_4(self):
        medians = self.medians(case_4)['PGA']
        aae(medians, [0.41615372, 0.22797466, 0.1936226], decimal=2)

    def test_case_5(self):
        f1, f2 = self.frequencies(case_5, 0.5, 1.0)
        aae(f1, 0.03, decimal=2)
        aae(f2, 0.003, decimal=3)

    def test_case_6(self):
        f1, f2 = self.frequencies(case_6, 0.5, 1.0)
        aae(f1, 0.05, decimal=2)
        aae(f2, 0.0077, decimal=3)

    def test_case_7(self):
        f1, f2 = self.frequencies(case_7, 0.5, 1.0)
        aae(f1, 0.02, decimal=2)
        aae(f2, 0.002, decimal=3)

    def test_case_8(self):
        # test for a GMPE requiring hypocentral depth, since it was
        # broken: https://bugs.launchpad.net/oq-engine/+bug/1334524
        # I am not really checking anything, only that it runs
        f1, f2 = self.frequencies(case_8, 0.5, 1.0)
        self.assertAlmostEqual(f1, 0)
        self.assertAlmostEqual(f2, 0)

    def test_case_9(self):
        # test for minimum_distance
        out = self.run_calc(case_9.__file__, 'job.ini', exports='csv')
        f = out['gmf_data', 'csv'][0]
        self.assertEqualFiles('gmf.csv', f)

        # test the realizations export
        [f] = export(('realizations', 'csv'), self.calc.datastore)
        self.assertEqualFiles('realizations.csv', f)

        # test ebruptures
        [ebr] = getters.get_ebruptures(self.calc.datastore)
        self.assertEqual(ebr.n_occ, 20)

    def test_case_10(self):
        # test importing an exposure with automatic gridding
        self.run_calc(case_10.__file__, 'job.ini')
        self.assertEqual(len(self.calc.datastore['sitecol']), 66)

    def test_case_11(self):
        # importing exposure + site model with duplicate sites
        with self.assertRaises(InvalidFile) as ctx:
            self.run_calc(case_11.__file__, 'job.ini')
        self.assertIn('duplicate sites', str(ctx.exception))

    def test_case_12(self):
        # test for DowrickRhoades2005Asc IPE with MMI
        out = self.run_calc(case_12.__file__, 'job.ini', exports='csv')
        gmf_data, sig_eps, _sitemesh = out['gmf_data', 'csv']
        self.assertEqualFiles('gmf.csv', gmf_data)
        self.assertEqualFiles('sig_eps.csv', sig_eps)

    def test_case_13(self):
        # multi-rupture scenario with 2 ruptures, 10 rlzs, 10 gmfs, 100 sites
        self.run_calc(case_13.__file__, 'job.ini')
        gmf_df = self.calc.datastore.read_df('gmf_data')
        self.assertEqual(len(gmf_df), 5)  # most GMFs are zeros

        # check the branches
        tbl = text_table(view('branches', self.calc.datastore))
        self.assertEqualFiles('expected/branches.org', gettemp(tbl))

    def test_case_14(self):
        # Swiss GMPEs with amplfactor
        self.run_calc(case_14.__file__, 'job.ini')
        self.assertEqual(len(self.calc.datastore['gmf_data/eid']), 1000)

    def test_case_15(self):
        # choosing invalid GMPE
        with self.assertRaises(RuntimeError) as ctx:
            self.run_calc(case_15.__file__, 'job.ini')
        self.assertIn("([AtkinsonBoore2006Modified2011], PGA): "
                      "CorrelationButNoInterIntraStdDevs:", str(ctx.exception))

    def test_case_16(self):
        # check exposures with exposureFields
        self.run_calc(case_16.__file__, 'job.ini')
        assetcol = self.calc.datastore['assetcol']
        self.assertEqual(len(assetcol), 2372)
        self.assertEqual(
            sorted(assetcol.array.dtype.names),
            ['ID_1', 'ID_2', 'NAME_1', 'NAME_2', 'OCCUPANCY', 'id',
             'ideductible', 'lat', 'lon', 'occupants_avg', 'occupants_night',
             'ordinal', 'site_id', 'taxonomy', 'value-area', 'value-contents',
             'value-nonstructural', 'value-number', 'value-structural'])

    def test_case_17(self):
        # CSV exposure in latin1
        self.run_calc(case_17.__file__, 'job.ini')
        rows = [row.decode('utf8').split(',')
                for row in self.calc.datastore['agg_keys'][:]]
        header = self.calc.oqparam.aggregate_by
        tbl = text_table(rows, header=header, ext='org')
        self.assertEqualFiles('agg_keys.org', gettemp(tbl))

    def test_case_18(self):
        # 1 rupture with KiteSurfaces, number_of_ground_motion_fields=10,
        # 3 GSIMs
        self.run_calc(case_18.__file__, 'job.ini')
        self.assertEqual(len(self.calc.datastore['rupgeoms']), 1)
        self.assertEqual(self.calc.datastore['ruptures'][0]['n_occ'], 30)

    def test_case_19(self):
        # reading CSV ruptures with missing TRTs
        self.run_calc(case_19.__file__, 'job.ini')
        self.assertEqual(len(self.calc.datastore['rupgeoms']), 1)

    def test_case_20(self):
        # epsilon_tau
        self.run_calc(case_20.__file__, 'job.ini')
        old = self.calc.datastore.read_df('gmf_data/sigma_epsilon', 'eid')
        self.run_calc(case_20.__file__, 'job.ini',
                      gsim_logic_tree_file='epsilon_tau.xml')
        aae(old.sig_inter_PGA.unique(), 0.3501)
        aae(old.eps_inter_PGA.mean(), 0.027470896)
        # `set_between_epsilon` sets `sig_inter` to zero
        new = self.calc.datastore.read_df('gmf_data/sigma_epsilon', 'eid')
        aae(new.sig_inter_PGA.unique(), 0)
        aae(new.eps_inter_PGA.mean(), 0.027470896)

    def test_case_21_stations(self):
        # conditioned gmfs; the numbers are quite different between AMD
        # and Intel machines (delta=.002) at 32 bit precision
        self.run_calc(case_21.__file__, 'job.ini', concurrent_tasks='0')
        fname, _, _ = export(('gmf_data', 'csv'), self.calc.datastore)
        self.assertEqualFiles('gmf-data.csv', fname, delta=.002)

        # check that stations are discarded when extracting avg_gmf
        aw = extract(self.calc.datastore, 'avg_gmf?imt=SA(0.1)')
        self.assertEqual(len(aw['SA(0.1)']), 571)

    def test_case_21_different_columns_stations(self):
        # conditioned gmfs
        with self.assertRaises(InvalidFile) as ctx:
            self.run_calc(case_21.__file__, 'job_different_columns.ini',
                          concurrent_tasks='0')
        self.assertIn("Fields {'custom_site_id'} present in",
                      str(ctx.exception))
        self.assertIn("were not found in", str(ctx.exception))

    def test_case_22(self):
        # check that exported GMFs are importable
        self.run_calc(case_22.__file__, 'job.ini')
        df0 = self.calc.datastore.read_df('gmf_data')
        gmfs, _, sites = export(('gmf_data', 'csv'), self.calc.datastore)
        self.assertEqualFiles('gmf-data.csv', gmfs)
        self.assertEqualFiles('sitemesh.csv', sites)
        self.run_calc(case_22.__file__, 'job_from_csv.ini')
        ds = self.calc.datastore

        # check the 4 sites and 4x10 GMVs were imported correctly
        self.assertEqual(len(ds['sitecol']), 4)
        self.assertEqual(len(ds['gmf_data/sid']), 40)
        df1 = self.calc.datastore.read_df('gmf_data')
        for gmv in 'PGA SA(0.3) SA(0.6) SA(1.0)'.split():
            for g1, g2 in zip(df0[gmv], df1[gmv]):
                assert abs(g1-g2) < 5E-6, (gmv, g1, g2)

    def test_case_22_bis(self):
        # check that exported GMFs are importable, with custom_site_id
        # and a filtered site collection
        self.run_calc(case_22.__file__, 'job_bis.ini')
        df0 = self.calc.datastore.read_df('gmf_data')
        gmfs, _, sites = export(('gmf_data', 'csv'), self.calc.datastore)
        self.assertEqualFiles('gmfdata.csv', gmfs)
        self.assertEqualFiles('sitemodel.csv', sites)
        self.run_calc(case_22.__file__, 'job_from_csv.ini',
                      gmfs_file='gmfdata.csv', sites_csv='sitemodel.csv')
        self.assertEqual(str(self.calc.sitecol),
                         '<SiteCollection with 1/1 sites>')
        ds = self.calc.datastore
        # check the 4 of 5 sites and 4x10 GMVs were imported correctly
        self.assertEqual(len(ds['sitecol']), 1)
        self.assertEqual(len(ds['gmf_data/sid']), 10)
        df1 = self.calc.datastore.read_df('gmf_data')
        for gmv in 'PGA SA(0.3) SA(0.6) SA(1.0)'.split():
            for g0, g1 in zip(df0[gmv], df1[gmv]):
                assert abs(g0-g1) < 6E-6, (gmv, g0, g1)

    def test_case_23(self):
        # check exposure with duplicates
        with self.assertRaises(nrml.DuplicatedID):
            self.run_calc(case_23.__file__, 'job.ini')

    def test_case_24_stations(self):
        # conditioned GMFs with AbrahamsonEtAl2014 (ry0)
        self.run_calc(case_24.__file__, 'job.ini')
        [f] = export(('avg_gmf', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/avg_gmf.csv', f,
                              ignore_gsd_fields, delta=1E-5)

    def test_case_24_station_with_zero_im_value_stations(self):
        # conditioned GMFs with AbrahamsonEtAl2014 (ry0)
        with self.assertRaises(InvalidFile) as ctx:
            self.run_calc(case_24.__file__,
                          'job_station_with_zero_im_value.ini')
        self.assertIn(
            'Please remove station data with zero intensity value from',
            str(ctx.exception))
        self.assertIn(
            'stationlist_seismic_zero_im_value.csv',
            str(ctx.exception))

    def test_case_26_stations(self):
        # conditioned GMFs with extreme_gmv
        self.run_calc(case_26.__file__, 'job.ini')
        [f] = export(('avg_gmf', 'csv'), self.calc.datastore)
        if sys.platform != 'darwin':
            self.assertEqualFiles('expected/avg_gmf.csv', f, delta=1E-3)

    def test_case_27(self):
        # TodorovicSilva2022NonParametric
        self.run_calc(case_27.__file__, 'job.ini')
        [f] = export(('avg_gmf', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/avg_gmf.csv', f, delta=1E-5)

    def test_case_28(self):
        # rupture_dict without msr
        self.run_calc(case_28.__file__, 'job.ini')
        [f] = export(('avg_gmf', 'csv'), self.calc.datastore)
        if sys.platform != 'darwin':
            self.assertEqualFiles('expected/avg_gmf.csv', f, delta=1E-5)
        rup = getters.get_ebruptures(self.calc.datastore)[0].rupture
        mesh = rup.surface.mesh
        aae(mesh.lons, [0., 0., 0., 0.])
        aae(mesh.lats, [-0.1296836,  0.1296836, -0.1296836,  0.1296836])

        # rupture_dict with msr
        self.run_calc(case_28.__file__, 'job2.ini')
        [f] = export(('avg_gmf', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/avg_gmf2.csv', f, delta=1E-5)
        rup = getters.get_ebruptures(self.calc.datastore)[0].rupture
        mesh = rup.surface.mesh
        aae(mesh.lons, [0., 0., 0., 0.])
        aae(mesh.lats, [-0.07377,  0.07377, -0.07377,  0.07377])

    def test_case_29(self):
        # conditioned GMFs all stations filtered
        self.run_calc(case_29.__file__, 'job.ini')
        [f] = export(('avg_gmf', 'csv'), self.calc.datastore)
        if sys.platform != 'darwin':
            self.assertEqualFiles('expected/avg_gmf.csv', f, delta=1E-5)

    def test_case_30(self):
        # ManeaEtAl2021 with site parameter f0
        self.run_calc(case_30.__file__, 'job.ini')
        [f] = export(('avg_gmf', 'csv'), self.calc.datastore)
        if sys.platform != 'darwin':
            self.assertEqualFiles('expected/avg_gmf.csv', f, delta=1E-5)

    def test_case_31(self):
        # reading a multisurface mesh with non-homogeneous sizes
        self.run_calc(case_31.__file__, 'job.ini')

    def test_case_32(self):
        # CanadaSHM6 GMPEs with ModifiableGMPE
        self.run_calc(case_32.__file__, 'job.ini')
        [f] = export(('avg_gmf', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/avg_gmf.csv', f, delta=1E-5)

    def test_case_33(self):
        # merge gmfs and events
        self.run_calc(case_33.__file__, 'job1.ini')
        ds1 = self.calc.datastore
        self.assertEqual(len(ds1['sitecol']), 45)
        self.assertEqual(len(ds1['gmf_data/sid']), 45)

        self.run_calc(case_33.__file__, 'job2.ini')
        ds2 = self.calc.datastore
        self.assertEqual(len(ds2['sitecol']), 27)
        self.assertEqual(len(ds2['gmf_data/sid']), 27)

        oq = ds1['oqparam']
        oq.number_of_logic_tree_samples = 1
        oq.inputs['gmfs'] = [ds1.filename, ds2.filename]
        fname = gettemp(suffix='.hdf5')
        with hdf5.File(fname, 'w') as h5:
            gmf_io.import_gmfs_hdf5(h5, oq)
        with hdf5.File(fname, 'r') as ds:
            sids = site.read_sitecol(ds).sids
            g_sids = ds['gmf_data/sid'][:]
            assert 'ruptures' not in ds
        aae(sids, numpy.unique(g_sids))
        self.assertEqual(len(g_sids), 45+2)

        # no GMFs, merge ruptures and events
        oq.ground_motion_fields = False
        fnames = [ds1.filename, ds2.filename]
        fname = gettemp(suffix='.hdf5')
        with hdf5.File(fname, 'w') as h5:
            gmf_io.import_ruptures_hdf5(h5, fnames)
        geoms = []
        with hdf5.File(fname, 'r') as ds:
            evs = ds['events'][:]
            rups = ds['ruptures'][:]
            geoms.extend(ds['rupgeoms'][:])
        aae(rups['e0'], [0, 1])
        aae(rups['geom_id'], [0, 1])
        self.assertEqual(len(rups), 2)
        self.assertEqual(len(geoms), 2)
        aae(evs['id'], [0, 1])
        aae(evs['rup_id'], [0, 1])
        aae(evs['rlz_id'], [0, 0])

    def test_case_34(self):
        # NZNSHM2022 gsims
        self.run_calc(case_34.__file__, 'job.ini')
        [f] = export(('avg_gmf', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/avg_gmf.csv', f, delta=1E-5)

    def test_case_35(self):
        # GMPETable with local file
        self.run_calc(case_35.__file__, 'job.ini')
        [f] = export(('avg_gmf', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/avg_gmf.csv', f, delta=1E-5)
        fname = os.path.join(os.path.dirname(case_35.__file__),
                             'Wcrust_med_rhypo.hdf5')
        try:
            # check that even by removing the .hdf5 table
            # the GMPETable can be instantiated, since
            # GsimLogicTree.__from__hdf5__ reads from the attributes
            os.rename(fname, fname + '.bak')
            gsim_lt = self.calc.datastore['full_lt'].gsim_lt
            print(gsim_lt)
        finally:
            os.rename(fname + '.bak', fname)

    def test_case_36(self):
        # Conditional gmm
        self.run_calc(case_36.__file__, 'job.ini')
        [f] = export(('avg_gmf', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/avg_gmf.csv', f, delta=1E-5)

    def test_case_37(self):
        # Test mgmpe wrapped around another mgmpe enacted from job file
        # (with_betw_ratio capability)
        self.run_calc(case_37.__file__, 'job.ini')
        [f] = export(('avg_gmf', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/avg_gmf.csv', f, delta=1E-5)
