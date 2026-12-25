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

import sys
import gzip
import shutil
import unittest
import pandas as pd
import numpy
from unittest import mock

from openquake.baselib import parallel, general, config, hdf5, performance
from openquake.baselib.general import decode, gettemp
from openquake.hazardlib import InvalidFile, nrml, calc
from openquake.hazardlib.cmakers import read_full_lt_by_label
from openquake.hazardlib.source.rupture import get_ruptures_aw
from openquake.hazardlib.source_group import read_src_group
from openquake.hazardlib.sourcewriter import write_source_model
from openquake.calculators import autogrid
from openquake.calculators.classical import ClassicalCalculator
from openquake.calculators.preclassical import CTX_EST
from openquake.calculators.views import view, text_table
from openquake.calculators.export import export
from openquake.calculators.extract import extract
from openquake.hazardlib.gsim.gmpe_table import interp_table
from openquake.calculators.tests import CalculatorTestCase, no_fastmean
from openquake.qa_tests_data.classical import (
    case_01, case_02, case_03, case_04, case_05, case_06, case_07, case_08,
    case_09, case_10, case_11, case_12, case_13, case_18, case_19, case_21,
    case_22, case_23, case_24, case_25, case_26, case_27, case_28, case_29,
    case_30, case_31, case_32, case_33, case_34, case_35, case_36, case_37,
    case_38, case_39, case_40, case_41, case_42, case_43, case_44, case_45,
    case_47, case_48, case_49, case_50, case_51, case_53, case_54, case_55,
    case_57, case_59, case_60, case_61, case_62, case_63, case_64, case_65,
    case_66, case_67, case_68, case_69, case_70, case_71, case_72, case_74,
    case_75, case_76, case_77, case_78, case_79, case_80, case_81, case_82,
    case_83, case_84, case_85, case_86, case_87, case_88, case_89, case_90,
    case_91, case_92, case_93, case_94, case_95, case_96, case_97, case_98
    )

ae = numpy.testing.assert_equal
aac = numpy.testing.assert_allclose


EPS = 1E-12

def get_dists(dstore):
    dic = general.AccumDict(accum=[])  # site_id -> distances
    rup = dstore['rup']
    for sid, dst in zip(rup['sids'], rup['rrup']):
        dic[sid].append(round(dst, 1))
    return {sid: sorted(dsts, reverse=True) for sid, dsts in dic.items()}


class ClassicalTestCase(CalculatorTestCase):

    def assert_curves_ok(self, expected, test_dir, delta=None, **kw):
        kind = kw.pop('kind', '')
        self.run_calc(test_dir, 'job.ini', **kw)
        ds = self.calc.datastore
        got = (export(('hcurves/' + kind, 'csv'), ds) +
               export(('hmaps/' + kind, 'csv'), ds) +
               export(('uhs/' + kind, 'csv'), ds))
        self.assertEqual(len(expected), len(got), str(got))
        for fname, actual in zip(expected, got):
            self.assertEqualFiles('expected/%s' % fname, actual,
                                  delta=delta)
        return got

    def test_case_01(self):
        self.assert_curves_ok(
            ['hazard_curve-PGA.csv', 'hazard_curve-SA(0.1).csv'],
            case_01.__file__)

        if parallel.oq_distribute() != 'no':
            info = text_table(view('job_info', self.calc.datastore))
            self.assertIn('task', info)
            self.assertIn('sent', info)
            self.assertIn('received', info)

            slow = view('task_cl:-1', self.calc.datastore)
            self.assertIn('taskno', slow)
            self.assertIn('time', slow)

        # there is a single source
        self.assertEqual(len(self.calc.datastore['source_info']), 1)

        # check npz export
        export(('hcurves', 'npz'), self.calc.datastore)

        # check extraction
        sitecol = extract(self.calc.datastore, 'sitecol')
        self.assertEqual(len(sitecol.array), 4)

        # check minimum_magnitude discards the source
        with self.assertRaises(RuntimeError) as ctx:
            self.run_calc(case_01.__file__, 'job.ini', minimum_magnitude='4.5')
        self.assertIn('All sources were discarded', str(ctx.exception))

    def test_case_01_quantile_maps_without_mean(self):
        # Exercise the few-sites path, including the hazard-map checks.
        self.run_calc(case_01.__file__, 'job.ini',
                      mean_hazard_curves='false', quantile_hazard_curves='0.5',
                      poes='0.01', max_sites_disagg='10')
        self.assertEqual(list(self.calc.oqparam.hazard_stats()),
                         ['quantile-0.5'])
        ds = self.calc.datastore
        # With one realization, its curves/maps equal the median outputs.
        for kind in ('hcurves', 'hmaps'):
            quantiles = ds.sel(kind + '-stats', stat='quantile-0.5')
            ae(quantiles, ds[kind + '-rlzs'][:])
            self.assertGreater(quantiles.max(), 0)

    def test_case_02(self):
        # test for Lanzano2019 with vs30 > 1500
        self.assert_curves_ok(['hazard_curve-PGA.csv'], case_02.__file__)

        # tested calc_mcurves
        src_groups = self.calc.csm.src_groups
        sitecol = self.calc.sitecol
        full_lt = self.calc.full_lt
        oq = self.calc.oqparam
        hcurves, gweights = calc.mean_rates.calc_mcurves(
            src_groups, sitecol, full_lt, oq)
        pga = self.calc.datastore['hcurves-stats'][0]
        aac(pga, hcurves, rtol=6e-5)
        aac(gweights, [1.])  # see case_06 for a nontrivial test

    def test_case_03(self):
        # test for min_mag, https://github.com/gem/oq-engine/issues/8941
        self.assert_curves_ok(['hazard_curve-PGA.csv'], case_03.__file__)

        # check missing vs30
        with self.assertRaises(ValueError) as ctx:
            self.run_calc(case_03.__file__, 'job_wrong.ini')
        self.assertIn("Please set a value for 'reference_vs30_value'",
                      str(ctx.exception))

    def test_case_04(self):
        # The simple fault's down-dip mesh changes with inferred spacing.
        # Here inferred selects 3 intervals where the default uses 2.
        self.run_calc(case_04.__file__, 'job.ini', rupture_mesh_spacing='4.7')
        [fname] = export(('uhs/mean', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/uhs_mesh_spacing.csv', fname)
        default = self.calc.datastore['source_info']['num_ruptures'][:]

        self.run_calc(case_04.__file__, 'job.ini', rupture_mesh_spacing='4.7',
                      dip_spacing='inferred')
        [fname] = export(('uhs/mean', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/uhs_inferred.csv', fname)
        automatic = self.calc.datastore['source_info']['num_ruptures'][:]
        self.assertFalse(numpy.array_equal(default, automatic))

    def test_case_05(self):
        # make sure `oq show rlz` works
        self.run_calc(case_05.__file__, 'job.ini')
        [fname] = export(('uhs/mean', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/uhs.csv', fname)
        trt, gsim = view('rlz:0', self.calc.datastore)[1]
        self.assertEqual(trt, 'Volcanic Shallow')
        self.assertEqual(gsim.__class__.__name__, 'TusaLanger2016RepiSP87SE')
        trt, gsim = view('rlz:1', self.calc.datastore)[1]
        self.assertEqual(trt, 'Volcanic Shallow')
        self.assertEqual(gsim.__class__.__name__, 'FaccioliEtAl2010')

    def test_case_06(self):
        # test with site-dependent logic trees
        with mock.patch.dict(config.memory, {'pmap_max_mb': .0006}):
            self.run_calc(case_06.__file__, 'job.ini')
        [fname] = export(('uhs/mean', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/uhs.csv', fname)

        # the default logic tree has 3 realizations, one of zero weight
        aac(self.calc.datastore['weights'][:], [.5, .5, 0])

        oq = self.calc.oqparam
        flt0, flt1, flt2 = read_full_lt_by_label(
            self.calc.datastore).values()
        toml = [gsim._toml for gsim in flt2.get_rlzs_by_gsim_dic()[0]]
        assert toml == [
            '[NSHMP2014]\ngmpe_name = "BooreEtAl2014"\nsgn = 0',
            '[NSHMP2014]\ngmpe_name = "CampbellBozorgnia2014"\nsgn = 0',
            '[NSHMP2014]\ngmpe_name = "ChiouYoungs2014"\nsgn = 0']
        sitecol = self.calc.sitecol
        sites0 = sitecol.filter(sitecol.ilabel == 0)
        sites1 = sitecol.filter(sitecol.ilabel == 1)
        sites2 = sitecol.filter(sitecol.ilabel == 2)
        src_groups = self.calc.csm.src_groups

        # check the mean hazard curves manually
        hcurve0, wei0 = calc.mean_rates.calc_mcurves(
            src_groups, sites0, flt0, oq)
        ae(wei0, [.5, .5, 0, 1.])
        hcurve1, wei1 = calc.mean_rates.calc_mcurves(
            src_groups, sites1, flt1, oq)
        ae(wei1, [.1, .9, 0, 1.])
        hcurve2, wei2 = calc.mean_rates.calc_mcurves(
            src_groups, sites2, flt2, oq)
        ae(wei2, [.5, .25, .25, 1.])
        pga0 = self.calc.datastore['hcurves-stats'][0]
        pga1 = self.calc.datastore['hcurves-stats'][1]
        pga2 = self.calc.datastore['hcurves-stats'][2]
        aac(hcurve0, pga0, rtol=3e-6)
        aac(hcurve1, pga1, rtol=3e-6)
        aac(hcurve2, pga2, rtol=3e-6)

    def test_case_06_disagg_by_src(self):
        # a single site with label Cascadia, affected by both TRTs;
        # the mean_rates_by_src must be computed with the gsim weights
        # of the label ([.1, .9, 0] for Active Shallow Crust) and not with
        # the default ones ([.5, .5, 0]), otherwise they are 36% off
        self.run_calc(case_06.__file__, 'job_dbs.ini')
        dstore = self.calc.datastore
        ae(self.calc.sitecol.ilabel, [1])
        itime = self.calc.oqparam.investigation_time
        got = dstore['mean_rates_by_src/array'][0].sum(axis=2)  # (M, L1)
        exp = calc.disagg.to_rates(dstore['hcurves-stats'][0, 0]) / itime
        aac(got, exp, atol=1e-6, rtol=1e-4)

    def test_case_06_sampling(self):
        # testing oversampling
        self.run_calc(case_06.__file__, 'job.ini',
                      number_of_logic_tree_samples='5')
        [fname] = export(('uhs/mean', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/uhs_sampling.csv', fname)

        oq = self.calc.oqparam
        flt0, flt1, flt2 = read_full_lt_by_label(
            self.calc.datastore).values()
        ae(flt0.rlzs['branch_path'], ['A~AA', 'A~BA', 'A~BA', 'A~BA', 'A~BA'])
        ae(flt1.rlzs['branch_path'], ['A~BA', 'A~BA', 'A~BA', 'A~BA', 'A~BA'])
        ae(flt2.rlzs['branch_path'], ['A~AA', 'A~BA', 'A~BA', 'A~CA', 'A~BA'])

        sitecol = self.calc.sitecol
        sites0 = sitecol.filter(sitecol.ilabel == 0)
        sites1 = sitecol.filter(sitecol.ilabel == 1)
        sites2 = sitecol.filter(sitecol.ilabel == 2)
        src_groups = self.calc.csm.src_groups

        # check the mean hazard curves manually
        hcurve0, wei0 = calc.mean_rates.calc_mcurves(
            src_groups, sites0, flt0, oq)
        aac(wei0, [0.2, 0.8, 0., 1.], atol=EPS)
        hcurve1, wei1 = calc.mean_rates.calc_mcurves(
            src_groups, sites1, flt1, oq)
        aac(wei1, [0., 1., 0., 1.], atol=EPS)
        hcurve2, wei2 = calc.mean_rates.calc_mcurves(
            src_groups, sites2, flt2, oq)
        aac(wei2, [0.2, 0.6, 0.2, 1.], atol=EPS)
        pga0 = self.calc.datastore['hcurves-stats'][0]
        pga1 = self.calc.datastore['hcurves-stats'][1]
        pga2 = self.calc.datastore['hcurves-stats'][2]
        aac(hcurve0, pga0, rtol=3e-6)
        aac(hcurve1, pga1, rtol=3e-6)
        aac(hcurve2, pga2, rtol=3e-6)

    def test_case_07(self):
        # make sure the Dummy GMPE works in event based too
        self.run_calc(case_07.__file__, 'job.ini',
                      calculation_mode='event_based')

    def test_case_08(self):
        # override_vs30 with 2 velocities
        self.run_calc(case_08.__file__, 'job.ini')
        [fname] = export(('hcurves/mean', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/hcurves.csv', fname)

    def test_case_09(self):
        # Macedo 2019 conditional GMPE based on KuehnEtAl2020SInter
        self.run_calc(case_09.__file__, 'job.ini')
        [f1] = export(('hcurves/mean', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/hazard_curve-mean-IA.csv', f1)
        
    def test_wrong_smlt(self):
        with self.assertRaises(InvalidFile):
            self.run_calc(case_01.__file__, 'job_wrong.ini')

    def test_sa_period_too_big(self):
        imtls = '{"SA(4.1)": [0.1, 0.4, 0.6]}'
        with self.assertRaises(ValueError) as ctx:
            self.run_calc(
                case_01.__file__, 'job.ini',
                intensity_measure_types_and_levels=imtls)
        self.assertEqual(
            'SA(4.1) is out of the period range defined for [SadighEtAl1997]',
            str(ctx.exception))

    def test_case_10(self):
        # Tests AlternativeCharacteristicMFD on both fault and area sources
        self.assert_curves_ok([
            'hazard_curve-mean-PGA.csv',
            'hazard_curve-mean-SA(0.5).csv'],
            case_10.__file__)
        # Check that from_reference_rates method gives identical
        # hazard curves to the regular method (with input params
        # backcalculated to get equivalent AC MFDs)
        hcurves1 = self.calc.datastore['hcurves-stats'][:]
        self.run_calc(case_10.__file__, 'job_refrates.ini')
        hcurves2 = self.calc.datastore['hcurves-stats'][:]
        # the sums over the tasks can differ in the last digits
        aac(hcurves1, hcurves2, rtol=1e-6)

    def test_case_11(self):
        # Check grid-adjusted GMPE
        self.assert_curves_ok(
            ['hazard_curve-mean-PGA.csv',
             'hazard_curve-mean-SA(0.5).csv',
             'hazard_curve-mean-SA(1.0).csv'], # SA(1.0) should not be adjusted
             case_11.__file__)                 # because no adjustments for it
                                               # in the grid hdf5

    def test_case_59(self):
        # GridAdjustedGMPE with the realization_index kwarg: 3 equal-weight
        # branches share one multi-realization HDF5 and read distinct
        # columns of the <term>_realizations stack. Check mean AND
        # per-branch curves so each realization_index's column selection
        # is exercised individually.
        self.assert_curves_ok(
            ['hazard_curve-mean-PGA.csv',
             'hazard_curve-mean-SA(0.5).csv',
             'hazard_curve-rlz-000-PGA.csv',
             'hazard_curve-rlz-000-SA(0.5).csv',
             'hazard_curve-rlz-001-PGA.csv',
             'hazard_curve-rlz-001-SA(0.5).csv',
             'hazard_curve-rlz-002-PGA.csv',
             'hazard_curve-rlz-002-SA(0.5).csv'],
            case_59.__file__)

    def test_case_12(self):
        # test Modified GMPE
        self.assert_curves_ok(
            ['hazard_curve-smltp_b1-gsimltp_b1_b2.csv'],
            case_12.__file__)

    def test_case_13(self):
        # Test specification of reference z1pt4: the site_model.csv carries
        # values which must be overridden by reference z1pt4 in the job file
        self.assert_curves_ok(
            ['hazard_curve-mean-SA(0.5).csv'],
            case_13.__file__)
        sitecol = self.calc.datastore['sitecol']
        aac(sitecol.z1pt4, [50, 50, 50])

        # Second check: -999 z1pt4 in the site_model triggers the MF13 Vs30
        # based inference (GEM fitting of CY14-Japan form to NIED data)
        self.run_calc(case_13.__file__, 'job_infer_z1pt4.ini')
        [got] = export(('hcurves/mean', 'csv'), self.calc.datastore)
        self.assertEqualFiles(
            'expected/hazard_curve-mean-SA(0.5)_infer_z1pt4.csv', got)

    def test_case_18(self):  # GMPEtable, PointMSR, 3 hypodepths
        self.run_calc(case_18.__file__, 'job.ini',
                      calculation_mode='preclassical')
        hc_id = str(self.calc.datastore.calc_id)
        # check also that I can start from preclassical with GMPETables
        self.assert_curves_ok(
            ['hazard_curve-mean_PGA.csv',
             'hazard_curve-mean_SA(0.2).csv',
             'hazard_curve-mean_SA(1.0).csv',
             'hazard_map-mean.csv',
             'hazard_uhs-mean.csv'],
            case_18.__file__,
            kind='stats', hazard_calculation_id=hc_id)
        [fname] = export(('realizations', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/realizations.csv', fname)
        self.calc.datastore.close()
        self.calc.datastore.open('r')

        # check exporting a single realization in CSV
        [fname] = export(('uhs/rlz-001', 'csv'),  self.calc.datastore)
        self.assertEqualFiles('expected/uhs-rlz-1.csv', fname)

        # extracting hmaps
        hmaps = extract(self.calc.datastore, 'hmaps')['all']['mean']
        self.assertEqual(hmaps.dtype.names, ('PGA', 'SA(0.2)', 'SA(1.0)'))

        # test gsim_lt is writeable as XML
        gnode = self.calc.datastore['full_lt'].gsim_lt.to_node()
        tmp = general.gettemp(suffix='.xml')
        with open(tmp, 'wb') as f:
            nrml.write([gnode], f)

    def getLG(self):
        return self.calc.datastore['hcurves-stats'][3, 0]

    def test_case_19(self):
        # Multifault + ZhaoEtAl2016SSlabPErg: pins the per-site closest-
        # section choice (argmin on cached rrups) so later geometry
        # changes surface a deliberate diff in the hazard curves.
        self.run_calc(case_19.__file__, 'job.ini')
        [f1] = export(('hcurves/mean', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/hazard_curve-mean.csv', f1)

    def test_case_21(self):
        # Sung 2022 EAS ergodic and non-ergodic (mean adjustment) at Site1,
        # EAS(1.0) and EAS(5.0)
        for suffix, job in [('ergodic', 'job_ergodic.ini'),
                            ('non_ergodic', 'job_non_ergodic.ini')]:
            self.run_calc(case_21.__file__, job)
            for fname in export(('hcurves/mean', 'csv'), self.calc.datastore):
                freq = '1.0' if '(1.000000)' in fname else '5.0'
                self.assertEqualFiles(
                    'expected/hazard_curve-mean-EAS(%s)_%s.csv' % (
                        freq, suffix), fname)

    def test_case_22(self):
        # crossing date line calculation for Alaska
        self.assert_curves_ok([
            '/hazard_curve-mean.csv',
            'hazard_map-mean.csv',
        ], case_22.__file__, delta=1E-6)

        data = self.calc.datastore['source_groups']
        self.assertEqual(data['tiles'], [10])
        self.assertEqual(data['blocks'], [2])

    def test_case_23(self):  # filtering away on TRT
        self.assert_curves_ok(['hazard_curve.csv'],
                              case_23.__file__, delta=1e-5)
        attrs = dict(self.calc.datastore['/'].attrs)
        self.assertIn('checksum32', attrs)
        self.assertIn('input_size', attrs)

    def test_case_24(self):  # UHS
        # this is a case with rjb, an hypocenter distribution, and collapse
        self.assert_curves_ok([
            'hazard_curve-PGA.csv', 'hazard_curve-PGV.csv',
            'hazard_curve-SA(0.025).csv', 'hazard_curve-SA(0.05).csv',
            'hazard_curve-SA(0.1).csv', 'hazard_curve-SA(0.2).csv',
            'hazard_curve-SA(0.5).csv', 'hazard_curve-SA(1.0).csv',
            'hazard_curve-SA(2.0).csv', 'hazard_uhs.csv'],
                              case_24.__file__, delta=1E-3)
        total = sum(src.num_ruptures for src in self.calc.csm.get_sources())
        self.assertEqual(total, 780)  # 260 x 3; 2 sites => 1560 contexts
        self.assertEqual(len(self.calc.datastore['rup/mag']), 1560)
        # NB: rjb is depth-independent, the hypocenters could be collapsed

    def test_case_25(self):  # negative depths
        self.assert_curves_ok(['hazard_curve-smltp_b1-gsimltp_b1.csv'],
                              case_25.__file__)

    def test_case_26(self):  # split YoungsCoppersmith1985MFD
        self.assert_curves_ok(['hazard_curve-rlz-000.csv'], case_26.__file__,
                              delta=2E-5)

    def test_case_27(self):  # Nankai mutex model
        self.assert_curves_ok(['hazard_curve.csv'], case_27.__file__,
                              delta=1E-5)
        expected = self.calc.datastore['hcurves-stats'][:]
        # make sure probs_occur are stored as expected
        probs_occur = self.calc.datastore['rup/probs_occur'][:]
        tot_probs_occur = sum(len(po) for po in probs_occur)
        # 2 atomic groups x 2 ruptures x 2 probabilities; there were 4
        # when the ruptures of the second atomic group were not stored
        self.assertEqual(tot_probs_occur, 8)

        # check mean_rates_by_src
        [fname] = export(('mean_rates_by_src', 'csv'), self.calc.datastore)
        self.assertEqualFiles("expected/mean_rates_by_src.csv", fname)

        # make sure the disaggregation runs
        hc_id = str(self.calc.datastore.calc_id)
        self.run_calc(case_27.__file__, 'job.ini',
                      hazard_calculation_id=hc_id,
                      calculation_mode='disaggregation',
                      truncation_level="3",
                      poes_disagg="0.02",
                      mag_bin_width="0.1",
                      distance_bin_width="10.0",
                      coordinate_bin_width="1.0",
                      num_epsilon_bins="6")

        # check relevant sources
        rel = view('relevant_sources:PGV', self.calc.datastore)
        fname = general.gettemp(text_table(rel, ext='org'))
        self.assertEqualFiles('expected/rel_source.org', fname)

        # rateSplit does not change these sources' occurrence rates.
        # Both uncertainty sets must retain the full atomic contribution,
        # with both the few-sites and many-sites task functions.
        # Compare the original site in both runs. The second site forces
        # the many-sites path.
        smlt = 'source_model_logic_tree_unc.xml'
        for kwargs in [{}, dict(disagg_by_src='false', max_sites_disagg='1',
                                sites='135.68 35.68, 135.69 35.68')]:
            self.run_calc(
                case_27.__file__, 'job.ini', **kwargs,
                source_model_logic_tree_file=smlt)
            actual = self.calc.datastore['hcurves-stats'][:1]
            aac(actual, expected, rtol=1E-6)

    def test_case_27_other(self):
        # the second atomic group has sources named other:03, other:04;
        # with disagg_by_src the rates of each atomic group must be
        # attributed to its own source, while they were all attributed to
        # the first group of the task, i.e. case=0 and other=9.39E-3
        self.run_calc(case_27.__file__, 'job_other.ini')
        mrs = self.calc.datastore['mean_rates_by_src']
        rates = dict(zip(mrs.src_id, mrs.array[0, 0, 0]))  # site 0, PGV
        aac([rates['case'], rates['other']], [5.1798E-3, 4.2115E-3],
            rtol=1E-4)
        # the total is the same as in case_27, where both groups are 'case'
        aac(rates['case'] + rates['other'], 9.3913E-3, rtol=1E-4)
        # the ruptures of both atomic groups are stored, see test_case_27
        probs_occur = self.calc.datastore['rup/probs_occur'][:]
        self.assertEqual(sum(len(po) for po in probs_occur), 8)

    def test_case_27_labels(self):
        # two close sites with different labels and the same gsim: the
        # atomic groups must be computed for both, while they were
        # computed only for the last label (0.0049 instead of 0.378)
        self.run_calc(case_27.__file__, 'job_labels.ini')
        ae(self.calc.sitecol.ilabel, [0, 1])
        hc = self.calc.datastore['hcurves-stats'][:, 0, 0, 0]  # PGV
        aac(hc, [0.3777862, 0.3783247], rtol=1e-5)

    def test_case_28(self):
        # Simple fault with hypoDepthDist
        self.assert_curves_ok(["hazard_curve-mean-PGA.csv"], case_28.__file__)

        # Same depth distribution but hypocentre fixed at 2/3 downdip
        self.assert_curves_ok(
            ["hazard_curve-mean-PGA_fixed_dip_frac.csv"],
            case_28.__file__,
            source_model_logic_tree_file=(
                'source_model_logic_tree_fixed_dip_frac.xml'))

        # Depth outside seismogenic zone must be rejected
        with self.assertRaises(ValueError) as ctx:
            self.run_calc(case_28.__file__, 'job.ini',
                          source_model_logic_tree_file=(
                              'source_model_logic_tree_depth_error.xml'))
        self.assertIn('hypo_depth_list 25.0 km is outside the '
                      'seismogenic zone [0.0, 20.0] km', str(ctx.exception))

        # Event-based on the same source goes through simple_fault
        # iter_ruptures(rates=True), where per-rupture rates must be
        # weighted by the depth-first allocation so poisson sampling
        # totals match the source's true annual rate
        self.run_calc(case_28.__file__, 'job_event_based.ini')
        self.assertEqual(len(self.calc.datastore['ruptures']), 93)
        self.assertEqual(len(self.calc.datastore['events']), 100)

    def test_case_29(self):  # non parametric source with 2 KiteSurfaces
        check = False

        # first test that the exported ruptures can be re-imported
        self.run_calc(case_29.__file__, 'job.ini',
                      calculation_mode='event_based',
                      ses_per_logic_tree_path='10')
        csv = extract(self.calc.datastore, 'ruptures').array
        rups = get_ruptures_aw(general.gettemp(csv, suffix='.csv'))
        self.assertEqual(len(rups), 1)

        # check what QGIS will be seeing
        aw = extract(self.calc.datastore, 'rupture_info')
        poly = gzip.decompress(aw.boundaries).decode('ascii')
        expected = '''POLYGON((0.17986 -0.00000, 0.13490 -0.00000, 0.08993 -0.00000, 0.04497 -0.00000, 0.00000 0.00000, 0.00000 0.04101, 0.00000 0.08202, 0.00000 0.12303, 0.00000 0.16404, 0.00000 0.20505, 0.00000 0.24606, 0.00000 0.28708, 0.04497 0.28708, 0.08993 0.28708, 0.13490 0.28708, 0.17987 0.28708, 0.17987 0.24606, 0.17987 0.20505, 0.17987 0.16404, 0.17986 0.12303, 0.17986 0.08202, 0.17986 0.04101, 0.17986 -0.00000, 0.17986 0.10000, 0.13490 0.10000, 0.08993 0.10000, 0.04497 0.10000, 0.00000 0.10000, 0.00000 0.14101, 0.00000 0.18202, 0.00000 0.22303, 0.00000 0.26404, 0.00000 0.30505, 0.00000 0.34606, 0.00000 0.38708, 0.04497 0.38708, 0.08993 0.38708, 0.13490 0.38708, 0.17987 0.38708, 0.17987 0.34606, 0.17987 0.30505, 0.17987 0.26404, 0.17987 0.22303, 0.17987 0.18202, 0.17986 0.14101, 0.17986 0.10000))'''
        self.assertEqual(poly, expected)

        # This is for checking purposes. It creates a .txt file that can be
        # read with QGIS
        if check:
            df = pd.DataFrame({'geometry': [poly, expected]})
            fname = general.gettemp(suffix='.csv')
            print('Saving %s' % fname)
            df.to_csv(fname)

        # then perform a classical calculation
        self.assert_curves_ok(['hazard_curve-PGA.csv'], case_29.__file__)

    def test_case_30(self):
        # Tests NIED specific variants of the anomalous intensity correction in
        # the MorikawaFujiwara2013 NE/SW subclassess
        self.assert_curves_ok([
            'hazard_curve-mean-PGA.csv',
            'hazard_curve-mean-SA(0.5).csv',
            'hazard_curve-mean-SA(1.0).csv'],
            case_30.__file__)

    def test_case_31(self):
        # Distributed sources with fixedDipFrac in hypoDepthDist
        self.assert_curves_ok(["hazard_curve-mean-PGA.csv"], case_31.__file__)

    def test_case_32(self):
        # source specific logic tree
        self.assert_curves_ok(['hazard_curve-mean-PGA.csv'], case_32.__file__)

    def test_case_33(self):
        # directivity
        self.assert_curves_ok(['hazard_curve-mean-PGA.csv'], case_33.__file__)

    def test_case_34(self):
        # Spectral averaging, with SA(2.0) also being computed to check
        # that GenericGmpeAvgSA can also computed non-AvgSA IMTs using
        # the underlying GMPE
        self.assert_curves_ok([
            'hazard_curve-mean-AvgSA.csv',
            'hazard_curve-mean-SA(2.0).csv'],
            case_34.__file__)

        # test prefer_global_site_params
        ae(self.calc.sitecol.vs30, [600])  # read vs30 from site_model.csv
        self.run_calc(case_34.__file__, 'job.ini', sites_file='site_model.csv',
                      site_model_file='', calculation_mode='preclassical')
        ae(self.calc.sitecol.vs30, [700])  # read vs30 from the job.ini

    def test_case_35(self):
        # cluster
        self.assert_curves_ok(['hazard_curve-rlz-000-PGA.csv'],
                              case_35.__file__)
    
    def test_case_36(self):
        # Test mag-dependent aratio using the linear_piecewise expression type
        # The compact area source keeps rupture generation fast.
        self.assert_curves_ok(["hazard_curve-mean-PGA.csv"], case_36.__file__)

        # Check that epistemic uncertainty on aratio is rejected when the
        # source uses aspectRatioFunction
        with self.assertRaises(ValueError) as ctx:
            self.run_calc(
                case_36.__file__, 'job.ini',
                source_model_logic_tree_file=(
                    'source_model_logic_tree_epistemic_error.xml'))
        # NB: the error is raised in the classical workers, i.e. inside a
        # parallel task, so the exception message is prefixed by the
        # traceback
        self.assertIn(
            "Cannot apply set_aspect_ratio to source '1': epistemic "
            "uncertainties on aspect ratio are not compatible with "
            "aspectRatioFunction", str(ctx.exception))

        # Check that aspectRatioFunction is rejected for kiteFaultSource
        with self.assertRaises(InvalidFile) as ctx:
            self.run_calc(
                case_36.__file__, 'job.ini',
                source_model_logic_tree_file=(
                    'source_model_logic_tree_kite_error.xml'),
                maximum_distance="50",
                rupture_mesh_spacing="20",
                complex_fault_mesh_spacing="20")
        self.assertIn(
            'aspectRatioFunction is not supported for a kiteFaultSource (id=kf1)',
            str(ctx.exception))

        # Check that specifying both ruptAspectRatio and aspectRatioFunction
        # in the same source is rejected
        with self.assertRaises(ValueError) as ctx:
            self.run_calc(
                case_36.__file__, 'job.ini',
                source_model_logic_tree_file=(
                    'source_model_logic_tree_both_aratio_error.xml'),
                maximum_distance="50",
                rupture_mesh_spacing="20",
                complex_fault_mesh_spacing="20")
        self.assertIn(
            "Source '1' specifies both ruptAspectRatio and aspectRatioFunction",
            str(ctx.exception))

    def test_case_37(self):
        # Christchurch
        self.assert_curves_ok(["hazard_curve-mean-PGA.csv",
                               "quantile_curve-0.16-PGA.csv",
                               "quantile_curve-0.5-PGA.csv",
                               "quantile_curve-0.84-PGA.csv"],
                              case_37.__file__)

    def test_case_38(self):
        # BC Hydro GMPEs with epistemic adjustments
        self.assert_curves_ok(["hazard_curve-mean-PGA.csv",
                               "hazard_uhs-mean.csv"],
                              case_38.__file__)

        # check override_vs30: all the sites are multiplied
        sitecol = self.calc.datastore['sitecol']
        ae(sitecol.custom_site_id,
           [b'1001:0', b'1001:1', b'1002:0', b'1002:1'])
        aac(sitecol.vs30, [500, 800, 500, 800])
        aac(sitecol.z1pt0, [228.885095, 31.070149, 228.885095, 31.070149],
            atol=1e-6)
        aac(sitecol.z2pt5, [0.979697, 0.572241, 0.979697, 0.572241],
            atol=1e-6)

    def test_case_39(self):
        # Test that unsupported IMTs in an IMT-dependent weighting scheme
        # in a GMM logic tree are not raising an error if they are set to
        # zero, and that they do raise an error if greater than zero. 
        self.assert_curves_ok(["hazard_curve-mean-PGA.csv",
                               "hazard_curve-mean-SA(0.2).csv",
                               "hazard_curve-mean-SA(1.0).csv"],
                              case_39.__file__)
        
        # Check that the GMC XML containing non-zero weights for the
        # unsupported IMTs raises an error
        with self.assertRaises(ValueError) as ctx:
            self.run_calc(case_39.__file__, 'job_bad_weights_gmc.ini')
        self.assertIn("Non-zero weights assigned to unsupported IMT(s) "
                      "(SA) for the GSIM [SiMidorikawa1999Asc]",
                      str(ctx.exception))

    def test_case_39_disagg_by_src(self):
        # Source contributions must use the weights of each IMT, including
        # GSIMs with zero default weight and nonzero weight for one IMT.
        for site_model in ('site_model.csv', 'sites_dbs.csv'):
            with self.subTest(site_model=site_model):
                self.run_calc(
                    case_39.__file__, 'job.ini', disagg_by_src='true',
                    site_model_file=site_model, investigation_time='2')
                ds = self.calc.datastore
                got = ds['mean_rates_by_src/array'][:].sum(axis=3)
                itime = self.calc.oqparam.investigation_time
                exp = calc.disagg.to_rates(
                    ds['hcurves-stats'][:, 0]) / itime
                aac(got, exp, atol=1E-7, rtol=1E-4)
                self.assertGreater(got[:, 0].max(), 0)

    def test_case_40(self):
        # NGA East
        self.assert_curves_ok([
            'hazard_curve-mean-PGV.csv', 'hazard_map-mean.csv'],
                              case_40.__file__)

        # checking fullreport can be exported, see https://
        # groups.google.com/g/openquake-users/c/m5vH4rGMWNc/m/8bcBexXNAQAJ
        export(('fullreport', 'rst'), self.calc.datastore)

    def test_case_41(self):
        # SERA Site Amplification Models including EC8 Site Classes and Geology
        self.assert_curves_ok(["hazard_curve-mean-PGA.csv",
                               "hazard_curve-mean-SA(1.0).csv"],
                              case_41.__file__)

    def test_case_42(self):
        # split/filter a long complex fault source with maxdist=1000 km
        self.assert_curves_ok(["hazard_curve-mean-PGA.csv",
                               "hazard_map-mean-PGA.csv"], case_42.__file__)

        # check pandas readability of hmaps-stats
        df = self.calc.datastore.read_df('hmaps-stats', 'site_id',
                                         dict(imt='PGA', stat='mean'))
        self.assertEqual(list(df.columns), ['stat', 'imt', 'poe', 'value'])

    def test_calibration_investigation_time(self):
        # get_rmap has already accumulated the rates over 50 years.
        # At 0.2 g an annual rate of 0.01 gives a PoE of 1 - exp(-0.5).
        oq = mock.Mock(investigation_time=50., poes=[1. - numpy.exp(-.5)])
        imtls = general.DictArray({'PGA': [.1, .2, .4]})
        rates = numpy.array([[.02, .01, .005]]) * oq.investigation_time
        aac(autogrid.get_hmaps(rates, imtls, oq), [[[.2]]])

    def test_calibration_only(self):
        # oq engine --calibrate job.ini: the calibration is stored and the
        # preclassical stops before the splitting of the sources
        self.run_calc(case_43.__file__, 'job.ini',
                      calculation_mode='preclassical',
                      calibration_only='true', concurrent_tasks='4')
        oq = self.calc.datastore['oqparam']
        self.assertEqual(oq.ps_grid_spacing, 30.)
        calib = self.calc.datastore.read_df('calibration')
        self.assertEqual(len(calib), 10)
        self.assertEqual(oq.ps_grid_levels, 0)
        self.assertNotIn('source_info', self.calc.datastore)

    # NB: using few sites, points and candidates to be fast; the full list
    # of candidates is checked in test_calibration_only
    @mock.patch.object(autogrid, 'NSITES', 20)
    @mock.patch.object(autogrid, 'GRID_SPACINGS', [45.])
    @mock.patch.object(autogrid, 'PS_DISTANCES', [25., 50.])
    @mock.patch.object(autogrid, 'DISTANCES_LEVELS', [(25., 0), (50., 2)])
    def test_calibration_levels(self):
        # the levels are calibrated only if neither ps_grid_levels nor
        # pointsource_distance are set
        def calib(**kw):
            self.run_calc(case_43.__file__, 'job.ini',
                          calculation_mode='preclassical',
                          area_source_discretization='30',
                          calibration_only='true', concurrent_tasks='4', **kw)
            df = self.calc.datastore.read_df('calibration')
            return self.calc.datastore['oqparam'], df
        oq, df = calib()
        self.assertEqual(set(df.ps_grid_levels), {0, 2})
        # the levels are not convenient, since with few sites and points
        # every 30 km there is little to gain from splitting the cells
        self.assertEqual(oq.ps_grid_levels, 0)

        # SPLIT_COST affects only the candidates with levels
        with mock.patch.object(autogrid, 'SPLIT_COST', 0):
            _, free = calib()
        key = ['ps_grid_spacing', 'pointsource_distance', 'ps_grid_levels']
        free = free.set_index(key).weight
        full = df.set_index(key).weight
        for k in full.index:
            if k[2]:
                self.assertGreater(full[k], free[k])
            else:
                self.assertAlmostEqual(full[k], free[k])

        # the chosen levels are stored and passed to the ContextMakers
        with mock.patch.object(autogrid, 'DISTANCES_LEVELS', [(50., 2)]):
            oq, _ = calib()
        self.assertEqual(oq.ps_grid_levels, 2)
        for cmaker in self.calc.cmakers.to_array():
            self.assertEqual(cmaker.ps_grid_levels, 2)

        # keeping the levels of the user
        for levels in (0, 1):
            oq, df = calib(ps_grid_levels=str(levels))
            self.assertEqual(oq.ps_grid_levels, levels)
            self.assertEqual(set(df.ps_grid_levels), {levels})
            self.assertEqual(set(df.pointsource_distance),
                             set(autogrid.PS_DISTANCES))

    def test_split_cost(self):
        # the split cells grow with the number of sites, up to all the cells
        src = mock.Mock(code=b'p', pdata={'array': numpy.zeros(10)})
        cmaker = mock.Mock(split_cost=2., site_fraction=1.)
        # there are at most 4 + 10 cells in two levels
        aac(autogrid._split_cost([src], cmaker, 2, 5), 10.)
        aac(autogrid._split_cost([src], cmaker, 2, 50), 28.)
        cmaker.site_fraction = .1
        aac(autogrid._split_cost([src], cmaker, 2, 5), 2.8)

    def test_magnitude_rounding(self):
        # case_43 has 82 sites and an area source; there are only 4 magnitudes
        # with the original width_of_mfd_bin
        hmaps, nctxs = [], []
        for rounding in ('0', '.3'):
            self.run_calc(case_43.__file__, 'job.ini', concurrent_tasks='4',
                          ps_grid_spacing='30', pointsource_distance='25',
                          width_of_mfd_bin='.1', magnitude_rounding=rounding)
            hmaps.append(self.calc.datastore['hmaps-stats'][:])
            nctxs.append(self.calc.cfactor[0])
        self.assertLess(nctxs[1], nctxs[0] * .6)
        aac(hmaps[1], hmaps[0], rtol=.02, atol=.002)

    def test_magnitude_rounding_fault(self):
        # simple fault with few sites; the magnitudes are rounded only if
        # the sites are more than max_sites_disagg
        def run(rounding, max_sites):
            self.run_calc(case_04.__file__, 'job.ini',
                          sites='-5.34 36.13, -5.1 36.3, -5.7 36.1',
                          max_sites_disagg=max_sites, hazard_maps='true',
                          magnitude_rounding=rounding)
            nrup = self.calc.datastore['source_info']['num_ruptures'].sum()
            return nrup, self.calc.datastore['hcurves-stats'][:]
        nrup, exact = run('0', '1')
        few, curves = run('.3', '1')
        self.assertLess(few, nrup * .5)
        ok = exact > 1E-3
        aac(curves[ok], exact[ok], rtol=.05)
        # the width is limited, see MAX_FAULT_STEP
        self.assertEqual(run('.5', '1')[0], few)
        # with few sites there is no rounding
        same, curves = run('.3', '10')
        self.assertEqual(same, nrup)
        aac(curves, exact)

    # NB: calibrate_group must run in the current process, since the mock of
    # random_filter does not see the calls performed in the workers
    @mock.patch.dict('os.environ', {'OQ_DISTRIBUTE': 'no'})
    def test_calibration_sampling(self):
        # with a sample of the point sources the rates and the weights must
        # be rescaled, or else the hazard and the errors are underestimated
        run_calibration = autogrid.run_calibration

        def reference(full_weight):
            refs = []

            def run(*args):
                res = run_calibration(*args)
                refs.append(res.get(autogrid.REFERENCE))
                return res
            with mock.patch.object(autogrid, 'FULL_WEIGHT', full_weight), \
                    mock.patch.object(autogrid, 'run_calibration', run):
                self.run_calc(case_43.__file__, 'job.ini',
                              calculation_mode='preclassical',
                              calibration_only='true', concurrent_tasks='4')
            return refs[0]  # the reference is computed in the first round

        full = reference(autogrid.FULL_WEIGHT)
        with mock.patch.object(autogrid, 'random_filter',
                               side_effect=autogrid.random_filter) as rf:
            sample = reference(0)
        rf.assert_called()
        self.assertEqual(rf.call_args[0][1], autogrid.MIN_FRACTION)
        # without rescaling the ratios would be around MIN_FRACTION
        aac(sample['rates'].sum() / full['rates'].sum(), 1, atol=.1)
        aac(sample['band'].sum() / full['band'].sum(), 1, atol=.1)
        aac(sample['weight'] / full['weight'], 1, atol=.1)

    # 18 calibration batches of 15-101 sources; with MAX_PAIRS=1 there
    # was a batch per source (1042 batches) and the test was 2x slower
    @mock.patch('openquake.calculators.autogrid.MAX_PAIRS', 100_000)
    def test_case_43(self):
        # this is a test for pointsource_distance and ps_grid_spacing=auto
        # it also checks running a classical after a preclassical
        # Force separate source batches and check their accumulated rates.
        # The model is small, so the calibration uses all the point sources.
        self.run_calc(case_43.__file__, 'job.ini',
                      calculation_mode='preclassical', concurrent_tasks='4')
        oq = self.calc.datastore['oqparam']
        self.assertEqual(oq.ps_grid_spacing, 30.)
        self.assertEqual(oq.pointsource_distance['default'], 25.)
        # All five candidates fail at 45 km, so the 30 km grid is tried.
        calib = self.calc.datastore.read_df('calibration')
        self.assertEqual(len(calib), 10)
        self.assertEqual(oq.ps_grid_levels, 0)
        hc_id = str(self.calc.datastore.calc_id)
        self.run_calc(case_43.__file__, 'job.ini',
                      hazard_calculation_id=hc_id, concurrent_tasks='4')
        data = self.calc.datastore.read_df('source_data')
        self.assertGreater(data.nrupts.sum(), 0)
        self.assertIn('nctxs', self.calc.datastore)
        self.assertGreater(self.calc.cfactor[2], 0)
        # the contexts without gridding are estimated in classical
        est = self.calc.datastore['nctxs'][0]
        self.assertEqual(est['exact'], int(self.calc.cfactor[4]))
        self.assertGreater(est['exact'], est['gridded'])
        [fname] = export(('hcurves/mean', 'csv'), self.calc.datastore)
        self.assertEqualFiles("expected/hazard_curve-mean-PGA.csv", fname)
        [fname] = export(('hmaps/mean', 'csv'), self.calc.datastore)
        self.assertEqualFiles("expected/hazard_map-mean-PGA.csv", fname)

        # there is a single CollapsedPointSources in source_info
        [info] = self.calc.datastore['source_info'][:]
        self.assertEqual(info['source_id'], b'156')
        self.assertEqual(info['code'], b'p')

    def test_case_44(self):
        # this is a test for shift_hypo. We computed independently the results
        # using the same input and a simpler calculator implemented in a
        # jupyter notebook
        self.assert_curves_ok(["hc-shift-hypo-PGA.csv"], case_44.__file__,
                              shift_hypo='true')
        self.assert_curves_ok(["hazard_curve-mean-PGA.csv"], case_44.__file__,
                              shift_hypo='false')

    def test_case_45(self):
        # Test use of setLowerSeismDepthAbsolute on area, mps and point sources
        self.assert_curves_ok(['hazard_curve-mean-PGA.csv'],
                              case_45.__file__)

    def test_case_47(self):
        # Mixture Model for Sigma using PEER (2018) Test Case 2.5b
        self.assert_curves_ok(["hazard_curve-rlz-000-PGA.csv",
                               "hazard_curve-rlz-001-PGA.csv"],
                              case_47.__file__, delta=1E-5)

    def test_case_48(self):
        # pointsource_distance effects on a simple point source.
        # This is case with 10 magnitudes and 2 hypodepths.
        # The maximum_distance is 110 km and the pointsource_distance 50 km.
        # Originally the distances weew was chosen very carefully, so that
        # after the approximation 3 ruptures got distances around 111 km and
        # were discarded even if their true distances were around 109 km!
        self.run_calc(case_48.__file__, 'job.ini')
        # 20 exact rrup distances for site 0 and site 1 respectively
        expect = numpy.array([[54.3, 109.8],
                             [54.1, 109.7],
                             [53.9, 109.4],
                             [53.7, 109.3],
                             [53.3, 108.9],
                             [53.3, 108.8],
                             [52.7, 108.3],
                             [52.7, 108.2],
                             [52.0, 107.5],
                             [51.9, 107.5],
                             [50.5, 106.1],
                             [50.4, 106.0],
                             [47.8, 103.2],
                             [47.7, 103.1],
                             [43.7, 98.8],
                             [43.6, 98.6],
                             [38.2, 92.0],
                             [38.0, 91.9],
                             [33.0, 82.3],
                             [32.8, 82.2]])
        dst = get_dists(self.calc.datastore)
        aac(dst[0], expect[:, 0], atol=.05)  # site 0
        aac(dst[1], expect[:, 1], atol=.05)  # site 1

        # This test shows in detail what happens to the distances
        # in presence of a pointsource_distance
        self.run_calc(case_48.__file__, 'job.ini', pointsource_distance='50')

        # 15 approx rrup distances for site 0 and site 1 respectively
        approx = numpy.array([[54.2, 109.7],
                              [53.8, 109.3],
                              [53.3, 108.8],
                              [52.7, 108.2],
                              [51.9, 107.5],
                              [50.5, 106.1],
                              [50.4, 106.0],
                              [47.8, 103.2],
                              [47.7, 103.1],
                              [43.7, 98.8],
                              [43.6, 98.6],
                              [38.2, 92.0],
                              [38.0, 91.9],
                              [33.0, 82.3],
                              [32.8, 82.2]])

        # approx distances from site 0 and site 1 respectively
        dst = get_dists(self.calc.datastore)
        aac(dst[0], approx[:, 0], atol=.05)  # site 0
        aac(dst[1], approx[:, 1], atol=.05)  # site 1

    def test_case_49(self):
        # serious test of amplification + uhs
        self.assert_curves_ok(['hcurves-PGA.csv', 'hcurves-SA(0.21).csv',
                               'hcurves-SA(1.057).csv', 'uhs.csv'],
                              case_49.__file__, delta=1E-5)

    def test_case_50(self):
        # serious test of amplification + uhs
        self.assert_curves_ok(['hcurves-PGA.csv', 'hcurves-SA(1.0).csv',
                               'uhs.csv'], case_50.__file__, delta=1E-5)

    def test_case_51(self):
        # Modifiable GMPE
        self.assert_curves_ok(['hcurves-PGA.csv', 'hcurves-SA(0.2).csv',
                               'hcurves-SA(2.0).csv', 'uhs.csv'],
                              case_51.__file__)

    def test_case_53(self):
        # Test case with 4-branch scaled backbone logic tree
        # (2 median, 2 stddev adjustments) using the ModifiableGMPE and the
        # period-independent adjustment factors
        self.assert_curves_ok(["hazard_curve-rlz-000-PGA.csv",
                               "hazard_curve-rlz-000-SA(0.5).csv",
                               "hazard_curve-rlz-001-PGA.csv",
                               "hazard_curve-rlz-001-SA(0.5).csv",
                               "hazard_curve-rlz-002-PGA.csv",
                               "hazard_curve-rlz-002-SA(0.5).csv",
                               "hazard_curve-rlz-003-PGA.csv",
                               "hazard_curve-rlz-003-SA(0.5).csv"],
                              case_53.__file__)

    def test_case_54(self):
        # Test case with 4-branch scaled backbone logic tree
        # (2 median, 2 stddev adjustments) using the ModifiableGMPE and the
        # period-dependent adjustment factors
        self.assert_curves_ok(["hazard_curve-rlz-000-PGA.csv",
                               "hazard_curve-rlz-000-SA(0.5).csv",
                               "hazard_curve-rlz-001-PGA.csv",
                               "hazard_curve-rlz-001-SA(0.5).csv",
                               "hazard_curve-rlz-002-PGA.csv",
                               "hazard_curve-rlz-002-SA(0.5).csv",
                               "hazard_curve-rlz-003-PGA.csv",
                               "hazard_curve-rlz-003-SA(0.5).csv"],
                              case_54.__file__)

        # check that disabling the stats causes an error
        with self.assertRaises(InvalidFile) as ctx:
            self.run_calc(case_54.__file__, 'job.ini',
                          individual_rlzs='false')
        self.assertIn('you disabled all statistics', str(ctx.exception))

    def test_case_55(self):
        # test with amplification function == 1
        self.assert_curves_ok(['hazard_curve-mean-PGA.csv'], case_55.__file__)
        hc_id = str(self.calc.datastore.calc_id)

        # test with amplification function == 2
        self.run_calc(case_55.__file__, 'job.ini',
                      hazard_calculation_id=hc_id,
                      amplification_file='amplification2.csv')
        [fname] = export(('hcurves/mean', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/ampl_curve-PGA.csv', fname)

        # test with amplification function == 2 and no levels
        self.run_calc(case_55.__file__, 'job.ini',
                      hazard_calculation_id=hc_id,
                      amplification_file='amplification2bis.csv')
        [fname] = export(('hcurves/mean', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/ampl_curve-bis.csv', fname)

    def test_case_57(self):
        # AvgPoeGMPE
        self.run_calc(case_57.__file__, 'job.ini')
        f1, f2 = export(('hcurves/mean', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/hcurve_PGA.csv', f1)
        self.assertEqualFiles('expected/hcurve_SA.csv', f2)

        # test for https://github.com/gem/oq-engine/issues/11512
        export(('realizations', 'csv'), self.calc.datastore)

        # checking missing region
        with self.assertRaises(InvalidFile) as ctx:
            self.run_calc(case_57.__file__, 'job_wrong.ini')
        self.assertIn('Missing site_model_file specifying the parameter region',
                      str(ctx.exception))

    def test_case_60(self):
        # pointsource approx with CampbellBozorgnia2003NSHMP2007
        # the hazard curve MUST be zero; it was not, originally,
        # due to a wrong dip angle of 0 instead of 90
        self.run_calc(case_60.__file__, 'job.ini')
        [f] = export(('hcurves/mean', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/hazard_curve.csv', f)

    def test_case_61(self):
        # kite fault
        self.run_calc(case_61.__file__, 'job.ini')
        [f] = export(('hcurves/mean', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/hcurve-mean.csv', f, delta=1E-5)

    def test_case_62(self):
        # multisurface with kite faults
        self.run_calc(case_62.__file__, 'job.ini')
        [f] = export(('hcurves/mean', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/hcurve-mean.csv', f, delta=1E-5)

    def test_case_63(self):
        # test soiltype
        self.run_calc(case_63.__file__, 'job.ini')
        [f] = export(('hcurves/mean', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/hazard_curve-mean-PGA.csv', f)

    def test_case_64(self):
        # LanzanoEtAl2016 with bas term
        self.run_calc(case_64.__file__, 'job.ini')
        [f] = export(('hcurves/mean', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/hcurve-mean.csv', f)

    def test_case_65(self):
        # multiFaultSource with infer_occur_rates=true
        self.run_calc(case_65.__file__, 'job.ini',
                      calculation_mode='preclassical')
        parent = self.calc.datastore
        self.assertEqual(set(parent['_multifault']),
                         {'sections', 'secparams', 'segments'})
        # A copied datastore can resolve the geometry without the old path.
        replica = general.gettemp(suffix='.hdf5')
        shutil.copyfile(parent.filename, replica)
        with hdf5.File(replica, 'r') as h5:
            [src] = read_src_group(h5, '0')
            self.assertEqual(src.hdf5path, replica)
            self.assertEqual(len(src.rupture_idxs), len(src.mags))
            self.assertTrue(src.get_sections(src.get_unique_idxs()))
        hc_id = str(parent.calc_id)
        self.run_calc(case_65.__file__, 'job.ini', hazard_calculation_id=hc_id)
        rates = self.calc.datastore['rup/occurrence_rate'][:]
        aac(rates, [0.105361, 0.356675], atol=5e-7)

        [f] = export(('hcurves/mean', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/hcurve-mean.csv', f, delta=1E-5)

        # reading/writing a multiFaultSource
        grp = read_src_group(self.calc.datastore, '0')
        [src] = grp  # there is a single group with a single source
        self.assertEqual(src.hdf5path, parent.filename)
        tmpname = general.gettemp()
        src._rupture_idxs = [
            tuple(map(str, idxs)) for idxs in src.rupture_idxs]
        out = write_source_model(tmpname, [grp])
        self.assertEqual(out[0], tmpname)
        self.assertEqual(out[1], tmpname + '.hdf5')

        # test disaggregation
        hc_str = str(self.calc.datastore.calc_id)
        self.run_calc(
            case_65.__file__, 'job.ini',
            calculation_mode='disaggregation',
            disagg_outputs='Mag',
            disagg_bin_edges='{"mag": [5.6, 6.0, 6.4, 6.8, 7.0, 7.2]}',
            hazard_calculation_id=hc_str)
        dbm = view('disagg:Mag', self.calc.datastore)
        fname = general.gettemp(text_table(dbm, ext='org'))
        self.assertEqualFiles('expected/disagg_by_mag_true.org', fname)

        # multiFaultSource with infer_occur_rates=false
        self.run_calc(
            case_65.__file__, 'job.ini',
            calculation_mode='disaggregation',
            infer_occur_rates='false',
            disagg_outputs='Mag',
            disagg_bin_edges='{"mag": [5.6, 6.0, 6.4, 6.8, 7.0, 7.2]}')
        dbm = view('disagg:Mag', self.calc.datastore)
        fname = general.gettemp(text_table(dbm, ext='org'))
        self.assertEqualFiles('expected/disagg_by_mag_false.org', fname)

    def test_case_66(self):
        # tile_spec
        self.run_calc(case_66.__file__, 'job.ini')  # tile_spec=[2,2]
        export(('hcurves', 'csv'), self.calc.datastore)
        export(('uhs', 'csv'), self.calc.datastore)
        [fname1] = export(('hmaps', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/hmap1.csv', fname1, delta=1E-4)
        self.run_calc(case_66.__file__, 'job.ini', tile_spec='[1,2]')
        [fname2] = export(('hmaps', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/hmap2.csv', fname2, delta=1E-4)

        # check that you can specify both a site and a site model and the
        # engine will automatically get the closest site model parameters
        self.run_calc(case_66.__file__, 'job1.ini',
                      calculation_mode='preclassical')
        self.assertEqual(self.calc.sitecol.vs30, [810.])

    def test_case_67(self):
        # filtered away multiFaultSource
        self.run_calc(case_67.__file__, 'job.ini')
        hcurves = self.calc.datastore['hcurves-stats'][:]
        self.assertEqual(hcurves.sum(), 0)

    def test_case_68(self):
        # Tests calculation of non-AvgSA IMTs using the underlying GMPE
        # specified within an indirect AvgSA GMPE when NO AvgSA IMTs are
        # specified in the job file.
        self.assert_curves_ok([
            'hazard_curve-mean-PGA.csv',
            'hazard_curve-mean-SA(0.1).csv',
            'hazard_curve-mean-SA(0.2).csv'],
            case_68.__file__)

    def test_case_69(self):
        # collapse areaSource with no nodal planes/hypocenters
        self.run_calc(case_69.__file__, 'job.ini')
        [f1] = export(('hcurves/mean', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/hcurve-mean.csv', f1)

    def test_case_70(self):
        # test bug https://github.com/gem/oq-engine/pull/7158
        self.run_calc(case_70.__file__, 'job.ini')
        [f1] = export(('hcurves/mean', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/hcurve-mean.csv', f1)

    def test_case_71(self):
        # Test use of table-based GMPE as the underlying GSIM when
        # using conditional GMPEs
        self.assert_curves_ok([
            "hazard_curve-mean-IA.csv",
            'hazard_curve-mean-PGA.csv',
            'hazard_curve-mean-PGV.csv'],
            case_71.__file__)

    def test_case_72(self):
        # reduced USA model
        self.run_calc(case_72.__file__, 'job.ini')
        # rlz#2 corresponds to the CambellBozorgnia2014
        [f] = export(('hcurves/rlz-002', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/hcurve-002.csv', f)

    def test_case_74(self):
        # test calculation with EAS
        self.run_calc(case_74.__file__, 'job.ini')
        [f1] = export(('hcurves/mean', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/hcurve-mean.csv', f1)

    def test_case_75(self):
        # test for duplicated section IDs
        with self.assertRaises(nrml.DuplicatedID):
            self.run_calc(case_75.__file__, 'job.ini',
                          source_model_logic_tree_file='wrong_ssmLT.xml')

        # test calculation with multi-fault
        self.run_calc(case_75.__file__, 'job.ini', disagg_by_src='false')
        [f1] = export(('hcurves/mean', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/hcurve-mean.csv', f1)

        # test the source is not split
        sinfo = self.calc.datastore['source_info'][:]
        self.assertEqual(decode(sinfo['source_id']), ['ufc3mean_0'])
        ae(sinfo['num_ruptures'], [5])

        # test calculation with multi-fault and disagg_by_src
        self.run_calc(case_75.__file__, 'job.ini')
        [f1] = export(('hcurves/mean', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/hcurve-mean.csv', f1)

        # test the source is split into 2 tags
        sinfo = self.calc.datastore['source_info'][:]
        self.assertEqual(decode(sinfo['source_id']),
                         ['ufc3mean_0@A', 'ufc3mean_0@B'])
        ae(sinfo['num_ruptures'], [4, 1])

        # test contexts
        ctx = view('rup:ufc3mean_0@A', self.calc.datastore)
        fname = general.gettemp(text_table(ctx, ext='org'))
        self.assertEqualFiles('expected/context.org', fname)

    def test_case_75_pre(self):
        # test preclassical without sites, as requested by Richard Styron
        self.run_calc(case_75.__file__, 'pre.ini')

        # reset .msparams to emulate reading csm without preclassical
        for src in self.calc.csm.get_sources():
            if src.code == b'F':
                delattr(src, 'msparams')
        self.calc.csm.set_msparams()

        # count the ruptures
        nrup = 0
        for src in self.calc.csm.get_sources():
            nrup += sum(1 for rup in src.iter_ruptures())
        self.assertEqual(nrup, 5)

    def test_case_76(self):
        # CanadaSHM6 GMPEs
        self.run_calc(case_76.__file__, 'job.ini')
        oq = self.calc.oqparam
        L = oq.imtls.size  # 25 levels x 9 IMTs
        L1 = L // len(oq.imtls)
        branches = self.calc.datastore['full_lt/gsim_lt'].branches
        gsims = [br.gsim for br in branches]
        df = self.calc.datastore.read_df('_rates')
        del df['sid']
        for g, gsim in enumerate(gsims):
            curve = numpy.zeros(L1, oq.imt_dt())
            df_for_g = df[df.gid == g]
            poes = numpy.zeros(L)
            poes[df_for_g.lid] = calc.disagg.to_probs(df_for_g.rate)
            for im in oq.imtls:
                curve[im] = poes[oq.imtls(im)]
            gs = gsim.__class__.__name__
            if 'submodel' in gsim._toml:
                gs += '_' + gsim.kwargs['submodel']
            got = general.gettemp(text_table(curve, ext='org'))
            delta = .0003 if sys.platform == 'darwin' else 1E-5
            self.assertEqualFiles('expected/%s.org' % gs, got, delta=delta)

    def test_case_77(self):
        # test calculation for modifiable GMPE with original tabular GMM
        self.run_calc(case_77.__file__, 'job.ini')
        [f1] = export(('uhs/mean', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/uhs-mean.csv', f1)

    def test_case_78(self):
        # test calculation for modifiable GMPE with original tabular GMM
        # NB: this is using a NegativeBinomialTOM
        self.run_calc(case_78.__file__, 'job.ini')
        [f1] = export(('hcurves/mean', 'csv'), self.calc.datastore)
        self.assertEqualFiles(
            'expected/hazard_curve-mean-PGA_NegBinomTest.csv', f1)

        # also test disaggregation with NegativeBinomialTOM
        # the model has only 2 ruptures
        hc_str = str(self.calc.datastore.calc_id)
        self.run_calc(
            case_78.__file__, 'job.ini',
            calculation_mode='disaggregation',
            disagg_outputs='Dist',
            disagg_bin_edges='{"dist": [0, 15, 30]}',
            hazard_calculation_id=hc_str)

        dbm = view('disagg:Dist', self.calc.datastore)
        fname = general.gettemp(text_table(dbm, ext='org'))
        self.assertEqualFiles('expected/disagg_by_dist.org', fname)

    def test_case_78_mfd_variants(self):
        # Negative-binomial MFD variants need their own occurrence PMFs.
        # In a previous refactoring the fast path reused them, giving the
        # same curves for the two realizations.
        kw = dict(source_model_logic_tree_file='source_logic_tree_mfd.xml',
                  ps_grid_spacing='0', individual_rlzs='true', poes='')
        self.run_calc(case_78.__file__, 'job.ini', **kw)
        curves = self.calc.datastore['hcurves-rlzs'][:]
        # Compute each variant separately as a reference for the fast path.
        with mock.patch('openquake.calculators.classical._make_results',
                        return_value=None):
            self.run_calc(case_78.__file__, 'job.ini', **kw)
        reference = self.calc.datastore['hcurves-rlzs'][:]
        aac(curves, reference, rtol=1E-5)
        self.assertFalse(numpy.allclose(curves[:, 0], curves[:, 1]))

    def test_case_79(self):
        # ModifiableGMPE with apply_swiss_site_specific_amplification_sa
        # alongside the unmodified EdwardsFah2013Foreland10Bars branch.
        # The modified branch must shift SA(0.2/0.4/0.6) but leave PGA
        # untouched relative to the unmodified branch.
        self.run_calc(case_79.__file__, 'job.ini')
        expected = ['hazard_curve-mean-PGA.csv',
                    'hazard_curve-mean-SA(0.2).csv',
                    'hazard_curve-mean-SA(0.4).csv',
                    'hazard_curve-mean-SA(0.6).csv']
        got = export(('hcurves/mean', 'csv'), self.calc.datastore)
        for fname, actual in zip(expected, got):
            self.assertEqualFiles('expected/%s' % fname, actual)
        curves = self.calc.datastore['hcurves-rlzs'][:]
        mdic = self.calc.oqparam.imtls.mdic
        aac(curves[:, 0, mdic['PGA']], curves[:, 1, mdic['PGA']])
        for imt in ('SA(0.2)', 'SA(0.4)', 'SA(0.6)'):
            m = mdic[imt]
            self.assertFalse(numpy.allclose(curves[:, 0, m], curves[:, 1, m]))

    def test_case_80(self):
        # New Madrid cluster with rup_mutex
        self.run_calc(case_80.__file__, 'job.ini')
        [f1] = export(('hcurves/mean', 'csv'), self.calc.datastore)
        self.assertEqualFiles(
            'expected/hazard_curve-mean-PGA.csv', f1)

        # test sampling
        self.run_calc(case_80.__file__, 'job.ini',
                      calculation_mode='event_based',
                      ground_motion_fields='false')
        rups = self.calc.datastore['ruptures'][()]
        rups.sort(order='id')
        tbl = text_table(rups[['source_id', 'n_occ', 'mag']], ext='org')
        self.assertEqualFiles('expected/rups.org', general.gettemp(tbl))

    def test_case_81(self):
        # Tests use of a tabular GMM and a non-tabular GMM, both with
        # extra parameters specified, both within mixture models
        self.assert_curves_ok([
            'hazard_curve-mean-PGA.csv'],
            case_81.__file__)

    def test_case_82(self):
        # two mps, only one should be collapsed and use reqv
        # The fixtures keep eight near-site points each to limit runtime.
        self.run_calc(case_82.__file__, 'job.ini')
        [f1] = export(('mean_rates_by_src', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/mean_rates_by_src.csv', f1)

    def test_case_83(self):
        # Non-ergodic Zhao
        self.run_calc(case_83.__file__, 'job.ini')
        [f1] = export(('hcurves/mean', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/hazard_curve-mean.csv', f1)

    def test_case_84(self):
        # three sources are identical except for their source_ids and a
        # small shift in latitude (otherwise check_same_sources would
        # complain); one is collapsed using reqv, while the other two are
        # specified as 'not collapsed' in the job file field
        # reqv_ignore_sources
        self.run_calc(case_84.__file__, 'job.ini')
        [f] = export(('mean_rates_by_src', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/rbs.csv', f)

    def test_case_85(self):
        # Macedo 2019 conditional GMPE based on AbrahamsonEtAl2015SInter
        self.run_calc(case_85.__file__, 'job.ini')
        [f1] = export(('hcurves/mean', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/hazard_curve-mean-IA.csv', f1)

    def test_case_86(self):
        # Comparing the revised indirect GMPE and the direct AvgSA GMPE
        # for AvgSA at multiple spectral periods
        self.assert_curves_ok([
            'hazard_curve-mean-AvgSA(0.1).csv',
            'hazard_curve-mean-AvgSA(0.75).csv',
            'hazard_curve-mean-AvgSA(2.0).csv',
            'hazard_curve-rlz-000-AvgSA(0.1).csv',
            'hazard_curve-rlz-000-AvgSA(0.75).csv',
            'hazard_curve-rlz-000-AvgSA(2.0).csv',
            'hazard_curve-rlz-001-AvgSA(0.1).csv',
            'hazard_curve-rlz-001-AvgSA(0.75).csv',
            'hazard_curve-rlz-001-AvgSA(2.0).csv'],
            case_86.__file__)

    def test_case_87(self):
        # Check execution of NGAEastUSGSGMPE with the Coastal Plains
        # site amplification model within a classical PSHA calculation
        self.assert_curves_ok([
            'hazard_curve-mean-SA(0.2).csv',
            'hazard_curve-mean-SA(1.0).csv',
            'hazard_curve-mean-SA(2.0).csv'],
            case_87.__file__)

    def test_case_88(self):
        # Check execution of the BA08 site term when specified as
        # an input argument within the Atkinson and Macias (2009)
        # GMM as required for the USA 2023 model
        self.assert_curves_ok([
            'hazard_curve-mean-PGA.csv',
            'hazard_curve-mean-SA(1.0).csv',
            'hazard_curve-mean-SA(2.0).csv'],
            case_88.__file__)

    def test_case_89(self):
        # Check execution of a calculation with some of the z1pt0
        # and z2pt5 set to -999 and the NGAWest2 GMMs (-999 values
        # will use z1pt0/z2pt5 computed from the NGAWest2 GMM's own
        # vs30 relationships)
        self.assert_curves_ok([
            'hazard_curve-mean-PGA.csv',
            'hazard_curve-mean-SA(1.0).csv',
            'hazard_curve-mean-SA(2.0).csv'],
            case_89.__file__)
        
        # Check execution of a calculation specifiying reference z1pt0
        # and z2pt5 values of -999 in the job file instead of in site
        # model file
        self.run_calc(case_89.__file__, 'job_ref.ini',
                      calculation_mode='preclassical')

        # And check z1pt0 of -100 m/s raises value error when compiling
        # the site collection from a CSV within a regular OQ calc
        with self.assertRaises(ValueError) as job:
            self.run_calc(case_89.__file__, 'job_error.ini')
        self.assertIn('float -100.0 < 0 or not equal to -999', str(job.exception))

    def test_case_90(self):
        # Check execution of conditional GMPEs specified within a
        # ModifiableGMPE. Here we test using Macedo et al. (2019)
        # for prediction of Arias Intensity and Abrahamson & Bhasin
        # (2020) for prediction of PGV with AbrahamsonGulerce2020SInter
        # as the underlying GMM used to condition predictions upon. This
        # test is also important because it ensures the reordering of the
        # means and sigmas per IMT are handled correctly (in the conditional
        # GMPEs we need to initially "skip" IMTs which are not supported by
        # the underlying GMPE).
        self.assert_curves_ok([
            "hazard_curve-mean-IA.csv",
            'hazard_curve-mean-PGA.csv',
            'hazard_curve-mean-PGV.csv',
            'hazard_curve-mean-SA(0.2).csv',
            'hazard_curve-mean-SA(1.0).csv'],
            case_90.__file__)

    def test_case_91(self):
        # Tests handling of IMTs when using GmpeIndirectAvgSA when
        # non-AvgSA IMTs also are specified in the job file (ensure there
        # is no overwrite of SA and AvgSA with the same ordinal - this
        # test in effect checks that different (and correct) hazard curves
        # are obtained for SA(0.1) and AvgSA(0.1) which of course have the
        # same period attribute - previously identical hazard curves were
        # being returned because of this being handled incorrectly).
        self.assert_curves_ok([
            "hazard_curve-mean-AvgSA(0.1).csv",
            'hazard_curve-mean-AvgSA(0.75).csv',
            'hazard_curve-mean-AvgSA(2.0).csv',
            'hazard_curve-mean-SA(0.1).csv'],
            case_91.__file__)

    def test_case_92(self):
        # Tests use of correlation models for indirect AvgSA relying on
        # the EmpiricalAvgSACorrelationModel class
        self.assert_curves_ok([
            'hazard_curve-mean-AvgSA(0.2).csv',
            'hazard_curve-mean-AvgSA(1.0).csv',
            "hazard_curve-mean-SA(0.2).csv",
            'hazard_curve-mean-SA(1.0).csv',],
            case_92.__file__)

    def test_case_93(self):
        # Tests GenericGmpeAvgSA and IndirecGmpeAvgSA with
        # table-based underlying GMPEs
        self.assert_curves_ok([
            "hazard_curve-mean-AvgSA(0.5).csv",
            "hazard_curve-mean-AvgSA(1.0).csv",
            'hazard_curve-mean-AvgSA(2.0).csv',
            "hazard_curve-mean-SA(0.5).csv",
            "hazard_curve-mean-SA(1.0).csv",
            'hazard_curve-mean-SA(2.0).csv'],
            case_93.__file__, concurrent_tasks='2')

        info = interp_table.cache_info()
        print(info)  # debug

    def test_case_94(self):
        # Tests applying a delta to sigma, tau and phi using mgmpe
        self.assert_curves_ok([
            'hazard_curve-mean-PGA.csv',
            'hazard_curve-mean-SA(0.5).csv'],
            case_94.__file__)

    def test_case_95(self):
        # Check that the tectonic region type of a padding source 800 km
        # far from the site does not change the hazard: the collapsing of
        # the point sources on a grid (ps_grid_spacing) must depend on
        # the position of the sources only, not on the other sources in
        # the same group
        self.run_calc(case_95.__file__, 'job_asc.ini')
        [fname] = export(('hcurves/mean', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/hazard_curve-mean-PGA.csv', fname)
        hcurves1 = self.calc.datastore['hcurves-stats'][:]

        # the padding source is in a different TRT, hence in another group
        self.run_calc(case_95.__file__, 'job_sea.ini')
        hcurves2 = self.calc.datastore['hcurves-stats'][:]
        aac(hcurves1, hcurves2, rtol=1E-6)

    def test_case_96(self):
        # a source with an uncertainty and magnitudes partially outside
        # the integration distance: the magnitudes with zero integration
        # distance must be ignored, not raise a KeyError (see _sextets).
        # The source is weighted in the preclassical before the
        # uncertainties are applied, i.e. before the magnitude filtering,
        # which is performed in the classical workers (see filter_mag)
        self.run_calc(case_96.__file__, 'job.ini')
        [fname] = export(('hcurves/mean', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/hazard_curve-mean-PGA.csv', fname)

    def test_case_97(self):
        # the logic tree has IMT-dependent weights for PGA and SA(1.0),
        # i.e. IMTs which are not a prefix of the IMTs of the calculation
        # (PGA, SA(0.2), SA(1.0)); the weights of each IMT must be taken
        # from the right column of the logic tree
        self.run_calc(case_97.__file__, 'job.ini')
        fast = self.calc.datastore['hcurves-stats'][:, 0]

        # the test is meaningful only if the weights of the logic tree are
        # IMT-dependent and are not aligned with the IMTs of the calculation
        full_lt = self.calc.datastore['full_lt'].init()
        self.assertEqual(full_lt.gsim_lt.wget.imti,
                         {'PGA': 0, 'SA(1.0)': 1, 'weight': 2})
        self.assertEqual(list(self.calc.oqparam.imtls),
                         ['PGA', 'SA(0.2)', 'SA(1.0)'])

        # the fastmean algorithm and the standard algorithm must agree
        with no_fastmean():
            self.run_calc(case_97.__file__, 'job.ini')
        slow = self.calc.datastore['hcurves-stats'][:, 0]
        aac(fast, slow, rtol=1E-6)

    def test_97_fastmean_view(self):
        # the fastmean view must return the mean hazard curve of the site
        self.run_calc(case_97.__file__, 'job.ini')
        ds = self.calc.datastore
        arr = view('fastmean:0', ds)
        mean = ds['hcurves-stats'][0, 0]  # the first stat is the mean
        for m, imt in enumerate(ds['oqparam'].imtls):
            aac(arr[imt], mean[m], rtol=1E-5)

    def test_97_mcurves(self):
        # calc_mcurves must use the IMT-dependent weights, like the
        # standard algorithm does
        self.run_calc(case_97.__file__, 'job.ini')
        oq = self.calc.oqparam
        oq.use_rates = True
        hcurves, _ = calc.mean_rates.calc_mcurves(
            self.calc.csm.src_groups, self.calc.sitecol,
            self.calc.full_lt, oq)
        mean = self.calc.datastore['hcurves-stats'][0, 0]
        aac(hcurves[0], mean, rtol=6E-5)

    def test_case_98(self):
        # Convert BSSA14 GMM to other horz comps (natively its RotD50)

        # target == native: no conversion applied, output stays in RotD50
        self.assert_curves_ok(
            ['hazard_curve-convert-to-rotd50-PGA.csv',
             'hazard_curve-convert-to-rotd50-SA(1.0).csv'],
            case_98.__file__, horiz_comp_to='rotd50')

        # RotD50 -> GEOM using the BK17 Table 2 RotD50/GMAR ratio
        self.assert_curves_ok(
            ['hazard_curve-convert-to-geometric_mean-PGA.csv',
             'hazard_curve-convert-to-geometric_mean-SA(1.0).csv'],
            case_98.__file__, horiz_comp_to='geometric_mean')

        # RotD50 -> Larger via the BK17 Larger/RotD50 ratio
        self.assert_curves_ok(
            ['hazard_curve-convert-to-greater_of_two_horizontal-PGA.csv',
             'hazard_curve-convert-to-greater_of_two_horizontal-SA(1.0).csv'],
            case_98.__file__,
            horiz_comp_to='greater_of_two_horizontal')

        # RotD50 -> RotD100 via the direct BK17 RotD100/RotD50 ratio
        self.assert_curves_ok(
            ['hazard_curve-convert-to-rotd100-PGA.csv',
             'hazard_curve-convert-to-rotd100-SA(1.0).csv'],
            case_98.__file__, horiz_comp_to='rotd100')


class FakeDatastoreCalculator:
    """
    Minimal object with the attributes read by
    ClassicalCalculator.post_execute
    """
    SLOW_TASK_ERROR = True
    MIN_EFFICIENCY = ClassicalCalculator.MIN_EFFICIENCY

    def __init__(self, h5):
        self.datastore = mock.MagicMock(calc_id=1)
        self.datastore.read_df.side_effect = (
            lambda key, index=None: h5.read_df(key, index))
        self.datastore.__getitem__.side_effect = lambda key: h5[key]


class ContextReductionTestCase(unittest.TestCase):
    def setUp(self):
        self.calc = object.__new__(ClassicalCalculator)
        self.calc.oqparam = mock.Mock(
            magnitude_rounding=0, collapse_precision=.03)
        self.calc.datastore = {
            'nctxs': numpy.array([(400, 0, 100, 0, 0)], CTX_EST)}

    def test_gridding_and_precision(self):
        self.calc.cfactor = numpy.array([96., 4., 100., 0., 0.])
        with self.assertLogs(level='INFO') as logs:
            self.calc.log_cfactor()
        self.assertIn('estimated reduction factor 4.17', logs.output[0])
        self.assertIn('removed only 4.0%', logs.output[1])
        self.assertIn('collapse_precision should be turned off',
                      logs.output[1])

    def test_magnitude_rounding(self):
        # the reduction is logged without suggesting to turn off anything
        self.calc.oqparam = mock.Mock(
            magnitude_rounding=.3, collapse_precision=0)
        self.calc.cfactor = numpy.array([50., 50., 100., 0., 0.])
        with self.assertLogs(level='INFO') as logs:
            self.calc.log_cfactor()
        self.assertEqual(len(logs.output), 1)
        self.assertIn('(gridding 4.00 x rounding 2.00)', logs.output[0])

        # with both parameters the two reductions cannot be separated
        self.calc.oqparam = mock.Mock(
            magnitude_rounding=.3, collapse_precision=.03)
        with self.assertLogs(level='INFO') as logs:
            self.calc.log_cfactor()
        self.assertIn('(gridding 4.00 x rounding and collapse 2.00)',
                      logs.output[0])

    def test_store_grid(self):
        self.calc.oqparam = mock.Mock(
            magnitude_rounding=0, collapse_precision=0, ps_grid_spacing=0)
        self.calc.datastore = {}
        self.calc.cfactor = numpy.array([96., 4., 100., 0., 0.])
        self.calc.store_grid()
        est = self.calc.datastore['nctxs'][0]
        self.assertEqual(est['collapsed'], 96)  # after collapse_precision
        self.assertEqual(est['gridded'], 100)  # gridded, before collapse
        self.assertEqual(est['exact'], 0)  # no estimate, not set

    def test_store_nogrid(self):
        # the estimate of the contexts without gridding goes in 'exact'
        self.calc.oqparam = mock.Mock(
            magnitude_rounding=0, collapse_precision=0, ps_grid_spacing=50)
        self.calc.datastore = {}
        self.calc.cfactor = numpy.array([96., 4., 100., 0., 400.])
        self.calc.store_grid()
        est = self.calc.datastore['nctxs'][0]
        self.assertEqual(est['exact'], 400)
        self.assertEqual(est['gridded'], 100)

    def test_store_exact(self):
        self.calc.oqparam = mock.Mock(
            magnitude_rounding=0, collapse_precision=.03, ps_grid_spacing=0)
        self.calc.datastore = {}
        self.calc.cfactor = numpy.array([96., 4., 0., 0., 0.])
        self.calc.store_grid()
        est = self.calc.datastore['nctxs'][0]
        self.assertEqual(est['exact'], 100)  # 96 after + 4 removed
        # an existing estimate is kept
        self.calc.datastore = {
            'nctxs': numpy.array([(400, 0, 0, 0, 0)], CTX_EST)}
        self.calc.store_grid()
        self.assertEqual(self.calc.datastore['nctxs'][0]['exact'], 400)

    def test_mixed_sources(self):
        # Include 50 ungridded contexts as well as the 100 gridded ones.
        self.calc.cfactor = numpy.array([130., 20., 100., 0., 0.])
        with self.assertLogs(level='INFO') as logs:
            self.calc.log_cfactor()
        self.assertIn('estimated reduction factor 3.46', logs.output[0])
        self.assertEqual(len(logs.output), 1)

    def test_pointsource_distance(self):
        self.calc.datastore = {
            'nctxs': numpy.array([(330, 100, 0, 0, 0)], CTX_EST)}
        self.calc.cfactor = numpy.array([100., 0., 0., 0., 0.])
        with self.assertLogs(level='INFO') as logs:
            self.calc.log_cfactor()
        self.assertIn('cfactor = 100, reduction factor 3.30 (psdist 3.30 x '
                      'collapse 1.00)',
                      logs.output[0])
        # 20 contexts removed by collapse_precision: 3.30 * 120 / 100
        self.calc.cfactor = numpy.array([100., 20., 0., 0., 0.])
        with self.assertLogs(level='INFO') as logs:
            self.calc.log_cfactor()
        self.assertIn('cfactor = 100, reduction factor 3.96 (psdist 3.30 x '
                      'collapse 1.20)',
                      logs.output[0])

    def test_gridding_without_collapse(self):
        self.calc.oqparam = mock.Mock(
            magnitude_rounding=0, collapse_precision=0)
        self.calc.cfactor = numpy.array([100., 0., 50., 0., 0.])
        with self.assertLogs(level='INFO') as logs:
            self.calc.log_cfactor()
        self.assertIn('cfactor = 100, estimated reduction factor 4.50 '
                      '(gridding)', logs.output[0])
        self.assertEqual(len(logs.output), 1)

    def test_warning_threshold(self):
        self.calc.datastore = {}
        for precision, removed, warn in [(.03, 9, True), (.03, 10, False),
                                         (0., 0, False)]:
            self.calc.oqparam.collapse_precision = precision
            self.calc.cfactor = numpy.array(
                [100 - removed, removed, 0., 0., 0.])
            with self.assertLogs(level='INFO') as logs:
                self.calc.log_cfactor()
            self.assertEqual(len(logs.output), 2 if warn else 1)
            self.assertNotIn('estimated', logs.output[0])

    def test_variants(self):
        # 300 contexts computed and 900 saved by the variant sources
        # optimization, i.e. 1200 contexts without the optimization
        self.calc.oqparam = mock.Mock(
            magnitude_rounding=0, collapse_precision=0, ps_grid_spacing=0)
        self.calc.datastore = {}
        self.calc.cfactor = numpy.array([300., 0., 0., 900., 0.])
        self.calc.store_grid()
        self.assertEqual(self.calc.datastore['nctxs'][0]['separate'], 1200)
        with self.assertLogs(level='INFO') as logs:
            self.calc.log_cfactor()
        self.assertIn('reduced the contexts from 1_200 to 300, a factor '
                      '4.00', logs.output[1])
        # an nctxs dataset stored by an older engine has no 'separate' field
        old = numpy.dtype(CTX_EST.descr[:4])
        self.calc.datastore = {'nctxs': numpy.array([(400, 0, 0, 0)], old)}
        self.calc.store_grid()
        est = self.calc.datastore['nctxs'][0]
        self.assertEqual(est['exact'], 400)
        self.assertEqual(est['separate'], 1200)


class CalibrateBatchTestCase(unittest.TestCase):

    def test_distance_near_tolerance(self):
        # Like ALS, with 14 out of 1200 values just over the tolerance
        # at 50 km. At 25 km the excess is too frequent and at 15 km
        # it is too large. A marginal result cannot change the spacing.
        ref = numpy.zeros((300, 2, 2))
        cm = mock.Mock(imtls=['PGA', 'SA(1.0)'])

        def result(weight, count, error):
            rates = ref.copy()
            rates[:count, 0, 0] = autogrid.ATOL * error
            return dict(rates=rates, weight=weight)

        coarse = {autogrid.REFERENCE: dict(rates=ref, band=ref),
                  (45, 50, 0): result(1, 14, 1.02),
                  (45, 15, 0): result(1, 14, 2.5)}
        fine = {(30, 15, 0): result(2, 14, 1.12),
                (30, 25, 0): result(3, 40, 1.02),
                (30, 50, 0): result(4, 14, 1.02),
                (30, 75, 0): result(5, 9, 1.02)}
        with mock.patch.object(autogrid, 'run_calibration',
                               side_effect=[coarse, fine]) as run, \
                mock.patch.object(autogrid, 'get_hmaps',
                                  side_effect=lambda r, im, oq: r):
            best = autogrid.select_candidate(
                {}, {0: cm}, ref, None, [30, 45],
                [(15, 0), (25, 0), (50, 0), (75, 0)], None,
                site_fraction=.02)
        self.assertEqual(best, (30, 50, 0))
        # with an error of 2.5 at 45 km, 15 km is not tried at 30 km
        self.assertEqual(run.call_args_list[1][0][0],
                         [(30, 25, 0), (30, 50, 0), (30, 75, 0)])

    def test_sample_points(self):
        # all the points below the limit, then a fraction inversely
        # proportional to the weight, but not less than MIN_FRACTION
        points = list(range(900))
        with mock.patch.object(autogrid, '_grid_and_weight',
                               lambda pts, *args: [(p, 10) for p in pts]):
            for limit, fraction in [
                    (9000, 1), (6750, .75), (90, autogrid.MIN_FRACTION)]:
                sample, factor = autogrid._sample_points(
                    points, None, 300., limit)
                aac(len(sample) / 900, fraction, atol=.05)
                aac(len(sample) * factor, 900)

    def test_single_group_is_parallel(self):
        # a Starmap with a single task runs also its subtasks sequentially,
        # unless the number of tasks is unknown; the limit is per group
        for ngroups in (1, 2):
            ids = range(ngroups)
            with mock.patch.object(autogrid.parallel, 'Starmap') as smap:
                autogrid.run_calibration(
                    [], {i: None for i in ids}, None, {i: None for i in ids},
                    None)
            args = smap.call_args[0][1]
            self.assertEqual(hasattr(args, '__len__'), ngroups > 1)
            self.assertEqual([a[-1] for a in args],
                             [autogrid.FULL_WEIGHT / ngroups] * ngroups)

    def test_exceedance_stats(self):
        # Two perfectly correlated values per site count as one site.
        norm = numpy.array([[[0., 0.]], [[2., 2.]], [[numpy.nan] * 2]])
        aac(autogrid._exceedance_stats(norm, .75), [.5, .25])
        aac(autogrid._exceedance_stats(norm, 1.), [.5, 0.])
        norm[1, 0, 1] = numpy.nan
        aac(autogrid._exceedance_stats(norm, .75), [1 / 3, 2 / 9])

    # a batch of point sources with no rupture close to the sites gives an
    # empty list of contexts, also for the reference (it happened in OPA)
    def test_no_contexts(self):
        cmaker = mock.Mock()
        cmaker.imtls.size = 3
        keys = [(45., 50., 0), autogrid.REFERENCE]
        cmaker.from_srcs.return_value = {50.: [], 100.: []}
        out = autogrid._calibrate_batch([], [0, 1], cmaker, keys)
        for key in keys:
            numpy.testing.assert_equal(out[key]['rates'], numpy.zeros((2, 3)))
        numpy.testing.assert_equal(out[autogrid.REFERENCE]['band'],
                                   numpy.zeros((2, 3)))


@unittest.skipIf(parallel.num_cores >= 64,
                 'the thresholds are meant for machines with few cores')
class SlowTasksTestCase(unittest.TestCase):
    """
    Check the detection of slow tasks in ClassicalCalculator.post_execute.
    The Starmap can generate subtasks with a different name (classical ->
    baseclassical) when the tasks are too slow, and each row of the
    starmap_info holds the efficiency (total_time / num_cores / max_time)
    and the max_time of the busy times of the workers. NB: this cannot be
    tested by running a calculation, since starmap_info is written only if
    there is more than one core, and with OQ_DISTRIBUTE=no there is a
    single core.
    """
    # each case is a list of (taskname, efficiency, maxtime) rows in the
    # starmap_info, followed by the expected outcome
    CASES = [
        # no info at all
        ([], False),
        # a single row, as in a classical calculation without splitting
        ([('classical', .9, 20.)], False),
        ([('classical', .4, 20.)], True),
        # the threshold is inclusive: an efficiency equal to MIN_EFFICIENCY
        # is acceptable
        ([('classical', .7, 20.)], False),
        ([('classical', .69, 20.)], True),
        # a split Starmap has a single classical row, since the busy times
        # of the baseclassical subtasks are summed to the classical ones
        ([('classical', .5, 20.)], True),
        # tasks so fast that the busy times are dominated by the startup
        # of the workers: the efficiency is meaningless (see eshm20)
        ([('classical', .24, .7)], False),
        # the time threshold is inclusive
        ([('classical', .5, 4.)], True),
        # below the time threshold the check is skipped (see eshm20)
        ([('classical', .5, 3.9)], False),
        # alaska has a busy time of about 4.8 seconds and must be checked
        ([('classical', .5, 4.8)], True),
        # a stray baseclassical row is not considered
        ([('baseclassical', .5, 20.)], False),
        # a calculation with no classical Starmap has no slow tasks
        ([('postclassical', .3, 20.)], False),
    ]

    def check(self, rows):
        # call post_execute on a Starmap with the given starmap_info
        fname = gettemp(suffix='.hdf5')
        performance.init_performance(fname)
        with hdf5.File(fname, 'a') as h5:
            # enough tasks to fill the workers, so that the check for
            # slow tasks is performed
            h5['grp_keys'] = numpy.array([b'%d' % i for i in range(100)])
            if rows:
                hdf5.extend(h5['starmap_info'],
                            numpy.array(rows, performance.starmap_info_dt))
        with hdf5.File(fname, 'r') as h5:
            ClassicalCalculator.post_execute(
                FakeDatastoreCalculator(h5), None)

    def test_slow_tasks(self):
        for rows, expected in self.CASES:
            with self.subTest(rows=rows):
                if expected:
                    with self.assertRaises(RuntimeError):
                        self.check(rows)
                else:
                    self.check(rows)  # must not raise
