# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2014-2026 GEM Foundation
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

import io
import os
import math
from types import SimpleNamespace
from unittest.mock import patch
import numpy
import pandas
import numpy.testing
from scipy.spatial.distance import pdist

from openquake.baselib import config
from openquake.baselib.hdf5 import read_csv
from openquake.baselib.general import countby, gettemp
from openquake.hazardlib import InvalidFile
from openquake.commonlib.datastore import read
from openquake.baselib.writers import write_csv
from openquake.commonlib.util import max_rel_diff_index
from openquake.commonlib.calc import gmvs_to_poes
from openquake.calculators.views import view
from openquake.calculators.export import export
from openquake.calculators.extract import extract
from openquake.calculators import event_based
from openquake.calculators.postproc import debug_rupture
from openquake.calculators.tests import CalculatorTestCase, strip_calc_id
from openquake.qa_tests_data.event_based import (
    blocksize, case_1, case_2, case_3, case_4, case_5, case_6, case_7,
    case_8, case_9, case_10, case_12, case_13, case_14, case_15, case_16,
    case_17,  case_18, case_19, case_20, case_21, case_22, case_23, case_24,
    case_25, case_26, case_27, case_28, case_29, case_30, case_31, case_32,
    case_33, case_34, case_35, src_mutex)
from openquake.qa_tests_data.event_based.spatial_correlation import (
    case_1 as sc1, case_2 as sc2, case_3 as sc3)

aac = numpy.testing.assert_allclose
ae = numpy.testing.assert_equal


def test_merge_dics_times():
    # the times of a rupture are in its last batch, which can be empty
    d1 = dict(gmfdata=pandas.DataFrame(dict(sid=[0])),
              sig_eps=numpy.zeros(1))
    d2 = dict(gmfdata=pandas.DataFrame(dict(sid=[])),
              sig_eps=numpy.zeros(0),
              times=numpy.array([(1, 0., 2., 1., 0)], event_based.rup_dt))
    out = event_based._merge_dics([d1, d2])
    numpy.testing.assert_equal(out['times']['rup_id'], [1])


def test_ce_workers(monkeypatch):
    # The L'Aquila scenario has 15 branches, but only four local workers.
    monkeypatch.setenv('OQ_DISTRIBUTE', 'processpool')
    monkeypatch.setattr(event_based.parallel, 'num_cores', 4)
    assert event_based._ce_workers(15) == 4
    assert event_based._ce_workers(2) == 2
    monkeypatch.setenv('OQ_DISTRIBUTE', 'no')
    assert event_based._ce_workers(15) == 1


def test_joint_memory_estimates():
    """Cover dense, chunked, and station-dominated memory estimates."""
    computer = SimpleNamespace(
        inp=SimpleNamespace(
            within_event_model=object(),
            imts_Y=range(4), imts_D=range(3)),
        cmaker=SimpleNamespace(oq=SimpleNamespace(
            correlation_strategy='circulant_embedding')),
        E=500)
    G = 1  # number of GSIMs
    N = 10_000  # number of target sites
    D = 100  # number of station sites
    T = 4 * N  # target variables: target IMTs times target sites
    Q = 3 * D  # observations: observed IMTs times station sites

    budget = (
        3 * 6_000_000 * 8 + 4 * Q * Q * 8 + T * 501 * 4)
    dense_size, _, dense_name, dense_block = (
        event_based._conditioned_memory(
            computer, D, G, N, compute_covs=True, memory_limit=budget))
    # Conservative peak: target matrices, target-station blocks, station
    # matrices, random samples, and the float32 result array.
    expected_dense = (
        4 * T * T * 8 + 2 * T * Q * 8 + 4 * Q * Q * 8 +
        T * 500 * 20 + T * 4)
    assert dense_size == expected_dense
    assert dense_name == 'dense joint conditioning workspace'
    assert dense_block is None

    ce_model = SimpleNamespace(SUPPORTS_CIRCULANT_EMBEDDING=True)
    scalable = SimpleNamespace(
        inp=SimpleNamespace(
            within_event_model=ce_model,
            imts_Y=range(4), imts_D=range(3)),
        cmaker=SimpleNamespace(oq=SimpleNamespace(
            correlation_strategy='circulant_embedding')),
        E=500, N=N)
    ce_size, _, ce_name, ce_block = event_based._conditioned_memory(
        scalable, D, G, N, compute_covs=True,
        memory_limit=8 * 1024 ** 3)
    assert ce_name == 'circulant conditioning workspace'
    assert ce_size <= 8 * 1024 ** 3
    assert ce_size >= T * Q * 8
    assert ce_block > 0

    chunked_size, _, chunked_name, block = (
        event_based._conditioned_memory(
            computer, D, G, N, compute_covs=False, memory_limit=budget))
    expected_chunked = 3 * 6_000_000 * 8 + 4 * Q * Q * 8 + T * 501 * 4
    assert chunked_size == expected_chunked
    assert chunked_name == 'chunked joint conditioning workspace'
    assert block == 6_000_000

    station_rich = SimpleNamespace(
        inp=SimpleNamespace(
            within_event_model=object(),
            imts_Y=range(1), imts_D=range(4)),
        E=1)
    station_size, _, _, block = event_based._conditioned_memory(
        station_rich, 10_000, G=1, N=1, compute_covs=False,
        memory_limit=budget)
    assert station_size >= 4 * (4 * 10_000) ** 2 * 8
    assert block == 4 * 10_000


def joint_prob_of_occurrence(gmvs_site_1, gmvs_site_2, gmv, time_span,
                             num_ses, delta_gmv=0.1):
    """
    Compute the Poissonian probability of a ground shaking value to be in the
    range [``gmv`` - ``delta_gmv`` / 2, ``gmv`` + ``delta_gmv`` / 2] at two
    different locations within a given ``time_span``.

    :param gmvs_site_1, gmvs_site_2:
        Lists of ground motion values (as floats) for two different sites.
    :param gmv:
        Reference value for computing joint probability.
    :param time_span:
        `investigation_time` parameter from the calculation which produced
        these ground motion values.
    :param num_ses:
        `ses_per_logic_tree_path` parameter from the calculation which produced
        these ground motion values. In other words, the total number of
        stochastic event sets.
    :param delta_gmv:
        the interval to consider
    """
    assert len(gmvs_site_1) == len(gmvs_site_2)
    half_delta = float(delta_gmv) / 2

    def gmv_close(v):
        return (gmv - half_delta <= v <= gmv + half_delta)
    count = 0
    for gmv_site_1, gmv_site_2 in zip(gmvs_site_1, gmvs_site_2):
        if gmv_close(gmv_site_1) and gmv_close(gmv_site_2):
            count += 1

    prob = 1 - math.exp(- (float(count) / num_ses))
    return prob


class EventBasedTestCase(CalculatorTestCase):

    def check_avg_gmf(self):
        # checking avg_gmf with a single site
        min_iml = self.calc.oqparam.min_iml
        df = self.calc.datastore.read_df('gmf_data', 'sid')
        weights = self.calc.datastore['weights'][:]
        rlzs = self.calc.datastore['events']['rlz_id']
        [(_sid, avgstd)] = event_based.compute_avg_gmf(
            df, weights[rlzs], min_iml).items()
        avg_gmf = self.calc.datastore['avg_gmf'][:]  # 2, N, M
        aac(avg_gmf[:, 0], avgstd)

    def test_compute_avg_gmf(self):
        rng = numpy.random.default_rng(42)
        E = 1000
        eids = numpy.arange(E)
        min_iml = numpy.array([.05])
        gmvs = rng.lognormal(mean=-2.0, sigma=.5, size=E)
        ok = gmvs >= min_iml
        self.assertEqual(ok.sum(), 975)
        gmf_df = pandas.DataFrame(dict(eid=eids[ok], gmv_0=gmvs[ok]),
                                  numpy.zeros(E, int)[ok])
        weights = numpy.ones(E)
        [(_sid, avgstd)] = event_based.compute_avg_gmf(
            gmf_df, weights, min_iml).items()
        aac(avgstd, [[0.134056], [1.620217]], atol=1E-6)

    def test_national_correlation(self):
        # Exceed max_sites_correl, with an irregular cluster and a far site.
        xy = numpy.random.default_rng(42).uniform(-.3, .3, (1200, 2))
        sites = ', '.join(f'{x:.6f} {y:.6f}' for x, y in xy) + ', 6 6'
        self.run_calc(
            sc1.__file__, 'job.ini', sites=sites, investigation_time='8',
            minimum_intensity='0.00001', truncation_level_between='0',
            ses_per_logic_tree_path='1', concurrent_tasks='1',
            within_event_correlation_model='DuNing2021',
            within_event_correlation_params='{}',
            correlation_strategy='circulant_embedding')
        gmfs = self.calc.datastore.read_df('gmf_data')
        self.assertEqual(gmfs.sid.nunique(), 1200)
        self.assertGreater(gmfs.eid.nunique(), 1)
        self.assertTrue(numpy.isfinite(gmfs.PGA).all())

        # One repeating rupture, with the between-event term switched off.
        # Correlating log PGA across events removes each site's mean and
        # scale. Average over pairs to limit Monte Carlo noise.
        pga = gmfs.pivot(index='sid', columns='eid', values='PGA')
        xyz = self.calc.datastore['sitecol'].xyz[pga.index]
        distances = pdist(xyz)
        rho = 1 - pdist(numpy.log(pga), 'correlation')
        self.assertAlmostEqual(rho[distances < 1].mean(), .9, delta=.1)
        self.assertAlmostEqual(rho[distances > 40].mean(), .4, delta=.2)

    def test_spatial_correlation(self):
        expected = {sc1: [0.99, 0.41],
                    sc2: [0.99, 0.64],
                    sc3: [0.99, 0.22]}

        for case in expected:
            self.run_calc(case.__file__, 'job.ini')
            oq = self.calc.oqparam
            self.assertEqual(list(oq.imtls), ['PGA'])
            dstore = read(self.calc.datastore.calc_id)
            gmf = dstore.read_df('gmf_data', 'sid')
            gmvs_site_0 = gmf.loc[0].PGA
            gmvs_site_1 = gmf.loc[1].PGA
            joint_prob_0_5 = joint_prob_of_occurrence(
                gmvs_site_0, gmvs_site_1, 0.5, oq.investigation_time,
                oq.ses_per_logic_tree_path)
            joint_prob_1_0 = joint_prob_of_occurrence(
                gmvs_site_0, gmvs_site_1, 1.0, oq.investigation_time,
                oq.ses_per_logic_tree_path)

            p05, p10 = expected[case]
            aac(joint_prob_0_5, p05, atol=.1)
            aac(joint_prob_1_0, p10, atol=.1)

    def test_blocksize(self):
        out = self.run_calc(blocksize.__file__, 'job.ini',
                            concurrent_tasks='3', exports='csv')
        [fname, _, sitefile] = out['gmf_data', 'csv']
        self.assertEqualFiles('expected/gmf-data.csv', fname)
        self.assertEqualFiles('expected/sites.csv', sitefile)

        out = self.run_calc(blocksize.__file__, 'job.ini',
                            concurrent_tasks='4', exports='csv')
        [fname, sig_eps, _] = out['gmf_data', 'csv']
        self.assertEqualFiles('expected/gmf-data.csv', fname)
        self.assertEqualFiles('expected/sig-eps.csv', sig_eps)

    def test_case_1(self):
        out = self.run_calc(case_1.__file__, 'job.ini', exports='csv,xml')

        etime = self.calc.datastore.get_attr('gmf_data', 'effective_time')
        self.assertEqual(etime, 80000.)  # ses_per_logic_tree_path = 80000
        imts = self.calc.datastore.get_attr('gmf_data', 'imts')
        self.assertEqual(imts, 'PGA')
        self.check_avg_gmf()

        # extracting a single rupture
        aw = extract(self.calc.datastore, 'ruptures?rup_id=0')
        self.assertIn(
            'seed,mag,rake,lon,lat,dep,multiplicity,trt,kind,mesh,extra\r',
            aw.array)
        self.assertIn("source_id=\'1\'", aw.array)

        # make sure ses_id >= 65536 is valid
        high_ses = (self.calc.datastore['events']['ses_id'] >= 65536).sum()
        self.assertGreater(high_ses, 1000)

        [fname] = export(('hcurves', 'csv'), self.calc.datastore)
        self.assertEqualFiles(
            'expected/hazard_curve-smltp_b1-gsimltp_b1.csv', fname)

        # compute hcurves in postprocessing and compare with inprocessing
        # take advantage of the fact that there is a single site
        df = self.calc.datastore.read_df('gmf_data', 'sid')
        oq = self.calc.datastore['oqparam']
        poes = gmvs_to_poes(df, oq.imtls, oq.ses_per_logic_tree_path)
        hcurve = self.calc.datastore['hcurves-stats'][0, 0]  # shape (M, L)
        aac(poes, hcurve)

        # test gsim_by_imt
        out = self.run_calc(case_1.__file__, 'job.ini',
                            ses_per_logic_tree_path='30',
                            gsim_logic_tree_file='gsim_by_imt_logic_tree.xml',
                            exports='csv')

        [fname, _, _] = out['gmf_data', 'csv']
        self.assertEqualFiles('expected/gsim_by_imt.csv', fname)

    def test_case_1_ruptures(self):
        with patch.dict(os.environ, {'OQ_SAMPLES': '.1'}):
            self.run_calc(case_1.__file__, 'job_ruptures.ini')
        self.assertEqual(len(self.calc.datastore['ruptures']), 4)
        [fname] = export(('events', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/events.csv', fname)

    def test_case_1_from_ses(self):
        self.run_calc(case_1.__file__, 'job_from_ses.ini')
        self.assertEqual(len(self.calc.datastore['events']), 4906)

    def test_depth_filter(self):
        # case_1 has ruptures at 4, 4, 5, 5 km: the cap removes the last two
        self.run_calc(case_1.__file__, 'job.ini',
                      ses_per_logic_tree_path='100',
                      maximum_rupture_depth="{'default': 4.5}")
        rups = self.calc.datastore['ruptures'][:]
        deep = rups['id'][rups['hypo'][:, 2] > 4.5]
        self.assertEqual(len(deep), 2)
        events = self.calc.datastore['events'][:]
        gmf_eids = numpy.unique(self.calc.datastore['gmf_data/eid'][:])
        ev = events[numpy.isin(events['id'], gmf_eids)]
        self.assertGreater(len(ev), 0)
        self.assertFalse(numpy.isin(ev['rup_id'], deep).any())

    def test_gmf_rows_limit(self):
        # gmf_data_rows is a limit on rows, not on bytes
        kw = dict(ses_per_logic_tree_path='100')
        self.run_calc(case_1.__file__, 'job.ini', **kw)
        nrows = len(self.calc.datastore['gmf_data/sid'])
        with patch.dict(config.memory, {'gmf_data_rows': str(nrows)}):
            self.run_calc(case_1.__file__, 'job.ini', **kw)  # no error
        with patch.dict(config.memory, {'gmf_data_rows': str(nrows - 1)}):
            with self.assertRaisesRegex(RuntimeError, 'gmf_data has'):
                self.run_calc(case_1.__file__, 'job.ini', **kw)

    def test_compare_with_classical(self):
        # the classical mean curves must come from the classical datastore
        self.run_calc(case_1.__file__, 'job.ini',
                      ses_per_logic_tree_path='100',
                      compare_with_classical='true')
        self.assertGreater(self.calc.rdiff, 0)

    def test_minimum_intensity(self):
        out = self.run_calc(case_2.__file__, 'job.ini', exports='csv',
                            minimum_intensity='0.2')

        [fname, _, _] = out['gmf_data', 'csv']
        self.assertEqualFiles('expected/minimum-intensity-gmf-data.csv', fname)

        # test gmf_data.hdf5 exporter
        [fname] = export(('gmf_data', 'hdf5'), self.calc.datastore)
        self.assertIn('gmf-data_', fname)

    def test_case_02(self):
        out = self.run_calc(case_2.__file__, 'job.ini', exports='csv',
                            concurrent_tasks='4')

        [gmfs, sig_eps, _sitefile] = out['gmf_data', 'csv']
        self.assertEqualFiles('expected/gmf-data.csv', gmfs)
        # this is a case with truncation_level=0: sig-eps.csv must be empty
        self.assertEqualFiles('expected/sig-eps.csv', sig_eps)

        [fname] = out['hcurves', 'csv']
        self.assertEqualFiles(
            'expected/hazard_curve-smltp_b1-gsimltp_b1.csv', fname)

        dstore = debug_rupture.main(self.calc.datastore.calc_id, '56,169')

        fnames = export(('gmf_data', 'csv'), dstore)  # gmfs, sigeps, sites
        self.assertEqualFiles('expected/sig_eps1.csv', fnames[1])
        self.assertEqualFiles('expected/gmf1.csv', fnames[0])

    def test_case_2bis(self):  # oversampling
        out = self.run_calc(case_2.__file__, 'job_2.ini', exports='csv,xml')
        [fname, _, _] = out['gmf_data', 'csv']  # 2 realizations, 1 TRT
        self.assertEqualFiles('expected/gmf-data-bis.csv', fname)
        for fname in out['hcurves', 'csv']:
            self.assertEqualFiles('expected/' + strip_calc_id(fname), fname,
                                  delta=1E-6)

    def test_case_3(self):  # 1 site, 1 rupture, 2 GSIMs, 10,000 years
        self.run_calc(case_3.__file__, 'job.ini')
        [f] = export(('avg_gmf', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/avg_gmf.csv', f)

        [f] = export(('ruptures', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/ruptures.csv', f)

        # check association events <-> GSIMs are 50-50 for full enum
        rlzs = self.calc.datastore['full_lt'].get_realizations()
        gsim = [rlz.gsim_rlz.value[0] for rlz in rlzs]
        edf = self.calc.datastore.read_df('events', 'id')
        edf['gsim'] = [gsim[r] for r in edf.rlz_id]
        A, S = edf.groupby('gsim').rlz_id.count()
        self.assertEqual(A, 4850)  # AkkarBommer2010 assocs
        self.assertEqual(S, 4952)  # SadighEtAl1997 assocs

        # check association events <-> GSIMs are 90-10 for sampling
        self.run_calc(case_3.__file__, 'job.ini',
                      number_of_logic_tree_samples=10000,
                      ses_per_logic_tree_path=1)
        rlzs = self.calc.datastore['full_lt'].get_realizations()
        gsim = [rlz.gsim_rlz.value[0] for rlz in rlzs]
        edf = self.calc.datastore.read_df('events', 'id')
        edf['gsim'] = [gsim[r] for r in edf.rlz_id]
        A, S = edf.groupby('gsim').rlz_id.count()
        self.assertEqual(A, 8765)  # AkkarBommer2010 assocs
        self.assertEqual(S, 1037)  # SadighEtAl1997 assocs

    def test_case_4(self):
        out = self.run_calc(case_4.__file__, 'job.ini', exports='csv')
        [fname] = out['hcurves', 'csv']
        self.assertEqualFiles(
            'expected/hazard_curve-smltp_b1-gsimltp_b1.csv', fname)

        # exercise preclassical
        self.run_calc(case_4.__file__, 'job.ini',
                      calculation_mode='preclassical')

    def test_case_5(self):
        out = self.run_calc(case_5.__file__, 'job.ini', exports='csv')
        [fname, _, _] = out['gmf_data', 'csv']
        self.assertEqualFiles('expected/%s' % strip_calc_id(fname), fname,
                              delta=1E-6)

        [fname] = export(('ruptures', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/ruptures.csv', fname, delta=1E-6)

        tmp = gettemp(extract(self.calc.datastore, 'ruptures').array)
        self.assertEqualFiles('expected/ruptures_full.csv', tmp, delta=1E-6,
                              check_text=True)

        # check MFD
        [f] = export(('event_based_mfd', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/mfd.csv', f, delta=1E-6)

    def test_case_6(self):
        # 2 models x 3 GMPEs, different weights
        self.run_calc(case_6.__file__, 'job.ini')

        # first check the number of generated ruptures
        num_rups = len(self.calc.datastore['ruptures'])
        self.assertEqual(num_rups, 1030)

        fnames = export(('hcurves', 'csv'), self.calc.datastore)
        expected = ['hazard_curve-mean.csv', 'quantile_curve-0.1.csv']
        for exp, got in zip(expected, fnames):
            self.assertEqualFiles('expected/%s' % exp, got)

        [fname] = export(('realizations', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/realizations.csv', fname)

        # comparing with the full calculation
        # weights = [0.3 , 0.18, 0.12, 0.2 , 0.12, 0.08] for 6 realizations
        self.check_avg_gmf()

    def test_case_7(self):
        # 2 models x 3 GMPEs, 1000 samples * 10 SES
        expected = [
            'hazard_curve-mean.csv',
        ]
        out = self.run_calc(case_7.__file__, 'job.ini', exports='csv')
        aw = extract(self.calc.datastore, 'realizations')
        dic = countby(aw.array, 'branch_path')
        self.assertEqual({b'A~A': 313,  # w = .6 * .5 = .30
                          b'A~B': 172,  # w = .6 * .3 = .18
                          b'A~C': 115,  # w = .6 * .2 = .12
                          b'B~A': 187,  # w = .4 * .5 = .20
                          b'B~B': 128,  # w = .4 * .3 = .12
                          b'B~C': 85},  # w = .4 * .2 = .08
                         dic)

        fnames = out['hcurves', 'csv']
        mean_eb = event_based.get_mean_curve(
            self.calc.datastore, 'PGA', slice(None))
        for exp, got in zip(expected, fnames):
            self.assertEqualFiles('expected/%s' % exp, got)
        mean_cl = event_based.get_mean_curve(
            self.calc.cl.datastore, 'PGA', slice(None))
        reldiff, _index = max_rel_diff_index(mean_cl, mean_eb, min_value=0.1)
        self.assertLess(reldiff, 0.06)

    def test_case_8(self):
        out = self.run_calc(case_8.__file__, 'job.ini', exports='csv')
        [fname] = out['ruptures', 'csv']
        self.assertEqualFiles('expected/rup_data.csv', fname, delta=1E-4)

    def test_case_9(self):
        # example with correlation: the site collection must not be filtered
        self.run_calc(case_9.__file__, 'job.ini', exports='csv')
        # this is a case where there are 2 ruptures and 1 gmv per site
        self.assertEqual(len(self.calc.datastore['gmf_data/eid']), 29)

    def test_case_10(self):
        # this is a case with multiple files in the smlt uncertaintyModel
        # and with sampling
        self.run_calc(case_10.__file__, 'job.ini')
        [fname] = export(('realizations', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/realizations.csv', fname)

    def test_case_12(self):
        out = self.run_calc(case_12.__file__, 'job.ini', exports='csv')
        [fname] = out['hcurves', 'csv']
        self.assertEqualFiles(
            'expected/hazard_curve-smltp_b1-gsimltp_b1_b2.csv', fname)

    def test_case_13(self):
        out = self.run_calc(case_13.__file__, 'job.ini', exports='csv')
        [fname, _, _] = out['gmf_data', 'csv']
        self.assertEqualFiles('expected/gmf-data.csv', fname)

        [fname] = out['hcurves', 'csv']
        self.assertEqualFiles(
            'expected/hazard_curve-smltp_b1-gsimltp_b1.csv', fname)

    def test_case_14(self):
        # sampling of a logic tree of kind `is_source_specific`
        out = self.run_calc(case_14.__file__, 'job.ini', exports='csv')
        [fname, _, _] = out['gmf_data', 'csv']
        self.assertEqualFiles('expected/gmf-data.csv', fname)

    def test_case_15(self):
        # an example for Japan testing also the XML rupture exporter
        self.run_calc(case_15.__file__, 'job.ini')
        [fname] = export(('ruptures', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/ruptures.csv', fname, delta=.004)

    def test_case_16(self):
        # an example with site model raising warnings and autogridded exposure
        # and GMF amplification too
        self.run_calc(case_16.__file__, 'job.ini')
        hid = str(self.calc.datastore.calc_id)
        self.run_calc(case_16.__file__, 'job.ini', hazard_calculation_id=hid)
        tmp = gettemp(view('global_gmfs', self.calc.datastore))
        self.assertEqualFiles('expected/global_gmfs.txt', tmp)

        # checking mea_tau_phi
        df = self.calc.datastore.read_df('mea_tau_phi')
        ae(len(df.rup_id.unique()), 1)
        ae(sorted(df.site_id.unique()), [101, 108])
        ae(sorted(df.gsim_id.unique()), [3])
        ae(sorted(df.imt_id.unique()), [0, 1, 2])
        ae(len(df.mea.unique()), 6)
        ae(len(df.tau.unique()), 3)
        ae(len(df.phi.unique()), 3)

    def test_case_17(self):  # oversampling
        # also, grp-00 does not produce ruptures
        expected = [
            'hazard_curve-mean.csv',
            'hazard_curve-rlz-001.csv',
            'hazard_curve-rlz-002.csv',
            'hazard_curve-rlz-003.csv',
            'hazard_curve-rlz-004.csv',
        ]
        # test the --hc functionality, i.e. that ruptures are read correctly
        self.run_calc(case_17.__file__, 'job.ini,job.ini', exports='csv')
        fnames = export(('hcurves', 'csv'), self.calc.datastore)
        for exp, got in zip(expected, fnames):
            self.assertEqualFiles('expected/%s' % exp, got)

    def test_case_18(self):  # oversampling, 3 realizations
        out = self.run_calc(case_18.__file__, 'job.ini', exports='csv')
        [fname, _, _] = out['gmf_data', 'csv']
        self.assertEqualFiles('expected/%s' % strip_calc_id(fname), fname,
                              delta=1E-6)

    def test_case_19(self):  # test for Vancouver using the NRCan15SiteTerm
        self.run_calc(case_19.__file__, 'job.ini')
        [gmf, _, _] = export(('gmf_data', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/gmf-data.csv', gmf)

        # a test with grid and site model
        self.run_calc(case_19.__file__, 'job_grid.ini')
        self.assertEqual(len(self.calc.datastore['ruptures']), 70)
        [fname] = export(('avg_gmf', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/avg_gmf.csv', fname)

        # error for missing intensity_measure_types
        with self.assertRaises(InvalidFile) as ctx:
            self.run_calc(
                case_19.__file__, 'job.ini',
                hazard_calculation_id=str(self.calc.datastore.calc_id),
                intensity_measure_types='')
        self.assertIn('There are no intensity measure types in',
                      str(ctx.exception))

    def test_case_20(self):  # test for Vancouver using the NRCan15SiteTerm
        self.run_calc(case_20.__file__, 'job.ini')
        [gmf, _, _] = export(('gmf_data', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/gmf-data.csv', gmf)

        # check the relevant_events
        E = extract(self.calc.datastore, 'num_events')['num_events']
        e = len(extract(self.calc.datastore, 'events'))
        self.assertEqual(e, E)

        # run again the GMF calculation, but this time from stored ruptures
        hid = str(self.calc.datastore.calc_id)
        self.run_calc(case_20.__file__, 'job.ini', hazard_calculation_id=hid)
        [gmf, _, _] = export(('gmf_data', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/gmf-data.csv', gmf)

    def test_case_21(self):
        self.run_calc(case_21.__file__, 'job.ini', exports='csv,xml')
        self.run_calc(case_21.__file__, 'job.ini',
                      ses_per_logic_tree_path='900',
                      number_of_logic_tree_samples='0')

    def test_case_22(self):
        out = self.run_calc(case_22.__file__, 'job.ini', exports='csv')
        [fname, _, _] = out['gmf_data', 'csv']
        self.assertEqualFiles('expected/%s' % strip_calc_id(fname), fname,
                              delta=1E-6)

        # testing slowest ruptures
        df = view('ruptimes', self.calc.datastore)
        self.assertEqual(list(df.columns), ['n_occ', 'nsites', 'mag',
                                            'rrup', 'time', 'weight',
                                            'task_no', 'surface'])

    def test_case_23(self):
        # case with implicit grid and site model on a larger grid
        out = self.run_calc(case_23.__file__, 'job.ini', exports='csv')
        [fname] = out['ruptures', 'csv']
        self.assertEqualFiles('expected/%s' % strip_calc_id(fname), fname,
                              delta=1E-4)
        sio = io.StringIO()
        write_csv(sio, self.calc.datastore['sitecol'].array)
        tmp = gettemp(sio.getvalue())
        self.assertEqualFiles('expected/sitecol.csv', tmp)

    def test_case_24(self):
        # This is a test for shift_hypo = true - The expected results are the
        # same ones defined for the case_44 of the classical methodology
        self.run_calc(case_24.__file__, 'job.ini')
        [fname] = export(('hcurves', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/hazard_curve-mean-PGA.csv', fname)

    def test_case_25(self):
        # logic tree common + extra, without extendModel
        # common1.xml contains "5" "6"
        # common2.xml contains "1" "2"
        # extra1.xml contains "3"
        # extra2.xml contains "4"
        # extra3.xml contains "7"
        self.run_calc(case_25.__file__, 'job.ini')
        mean = export(('hcurves', 'csv'), self.calc.datastore)[0]
        self.assertEqualFiles('expected/hazard_curve-PGA.csv', mean)

    def test_case_25_bis(self):
        # this is the equivalent of case_25 but using extendModel
        self.run_calc(case_25.__file__, 'job2.ini')
        mean = export(('hcurves', 'csv'), self.calc.datastore)[0]
        self.assertEqualFiles('expected/hazard_curve2-PGA.csv', mean)

    def test_case_25_tris(self):
        # test with common1.xml present into branchs and sampling
        self.run_calc(case_25.__file__, 'job_common.ini')
        mean = export(('ruptures', 'csv'), self.calc.datastore)[0]
        self.assertEqualFiles('expected/ruptures.csv', mean)

    def test_case_26_land(self):
        # cali landslide simplified
        self.run_calc(case_26.__file__, 'job_land.ini')
        df = self.calc.datastore.read_df('gmf_data', 'sid')
        pd_mean = df[df.JibsonEtAl2000Landslides_DispProb > 0
                     ].JibsonEtAl2000Landslides_DispProb.mean()
        nd_mean = df[df.JibsonEtAl2000Landslides_Disp > 0
                     ].JibsonEtAl2000Landslides_Disp.mean()
        self.assertGreater(pd_mean, 0)
        self.assertGreater(nd_mean, 0)
        [fname, _, _] = export(('gmf_data', 'csv'), self.calc.datastore)
        arr = read_csv(fname, {'custom_site_id': str, None: float})[:2]
        self.assertEqual(arr.dtype.names,
                         ('event_id', 'gmv_IA',
                          'JibsonEtAl2000Landslides_Disp',
                          'JibsonEtAl2000Landslides_DispProb',
                          'custom_site_id'))

    def test_case_26_liq(self):
        # cali liquefaction simplified
        self.run_calc(case_26.__file__, 'job_liq.ini')
        [fname] = export(('avg_gmf', 'csv'), self.calc.datastore)
        self.assertEqualFiles('avg_gmf.csv', fname)

        # check hazard maps and hazard curves, as requested by Catarina
        [hmap] = export(('hmaps', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/hazard_map-mean.csv', hmap,
                              delta=.03)  # very different AMD vs Intel

        '''# commmented since the headers are slightly different AMD va Intel
        hcurves = export(('hcurves', 'csv'), self.calc.datastore)
        for hcurve in hcurves:
            imt = hcurve.split('_')[-2]
            self.assertEqualFiles(f'expected/hcurve-{imt}.csv', hcurve)
        '''

    def test_case_27(self):
        # ruptures only
        self.run_calc(case_27.__file__, 'job.ini',
                      ground_motion_fields="false")
        self.assertEqual(len(self.calc.datastore['ruptures']), 17)

    def test_case_28(self):
        out = self.run_calc(case_28.__file__, 'job.ini', exports='csv')
        [fname, _, _] = out['gmf_data', 'csv']
        self.assertEqualFiles('expected/%s' % strip_calc_id(fname), fname,
                              delta=1E-6)

    def test_case_29(self):
        # sampling nonpoissonian multiFaultSources
        self.run_calc(case_29.__file__, 'job.ini', exports='csv')
        [f] = export(('ruptures', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/ruptures.csv', f, delta=1E-5)

        # make sure we are not storing far away ruptures
        r = self.calc.datastore['ruptures'][:]
        [lon] = self.calc.sitecol.lons
        [lat] = self.calc.sitecol.lats
        # check bounding box close to the site
        deltalon = (r['maxlon'] - lon).max()
        deltalat = (r['maxlat'] - lat).max()
        assert deltalon <= .651, deltalon
        assert deltalat <= .49, deltalat
        deltalon = (lon - r['minlon']).max()
        deltalat = (lat - r['minlat']).max()
        assert deltalon <= .35, deltalon
        assert deltalat == .0, deltalat

        # check ruptures.csv
        rups = extract(self.calc.datastore, 'ruptures')
        csv = gettemp(rups.array)
        self.assertEqualFiles('expected/full_ruptures.csv', csv, delta=1E-5)

        # check GMFs
        files = export(('gmf_data', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/gmf_data.csv', files[0], delta=1E-4)

        # sampling multiFaultSources with infer_occur_rates
        self.run_calc(case_29.__file__, 'job.ini', exports='csv',
                      infer_occur_rates='true', ground_motion_fields='false')
        [f] = export(('ruptures', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/ruptures2.csv', f, delta=1E-5)

        # check the full_ruptures can be imported in a scenario
        self.run_calc(case_29.__file__, 'scenario.ini')

    def test_overflow(self):
        too_many_imts = {'SA(%s)' % period: [0.1, 0.2, 0.3]
                         for period in numpy.arange(0.1,  1, 0.001)}
        with self.assertRaises(ValueError) as ctx:
            self.run_calc(
                case_2.__file__, 'job.ini',
                intensity_measure_types_and_levels=str(too_many_imts))
        self.assertEqual(str(ctx.exception),
                         'The event_based calculator is restricted '
                         'to 256 imts, got 900')

    def test_src_mutex(self):
        out = self.run_calc(src_mutex.__file__, 'job.ini', exports='csv')
        [fname] = out['ruptures', 'csv']
        self.assertEqualFiles('expected/ruptures.csv', fname, delta=1E-6)
        [fname] = out['event_based_mfd', 'csv']
        self.assertEqualFiles('expected/event_based_mfd.csv', fname,
                              delta=1E-6)

    def test_30(self):
        # build the ruptures, then the GMFs
        out = self.run_calc(case_30.__file__, 'job_CND.ini', exports='csv')
        hc_id = self.calc.datastore.calc_id
        [fname] = out['ruptures', 'csv']
        self.assertEqualFiles('expected/ruptures.csv', fname, delta=1E-6)

        # make sure starting from ruptures without logic tree is possible
        self.run_calc(case_30.__file__, 'job_CND.ini', sites='-124 51',
                      ground_motion_fields='true',
                      intensity_measure_types='PGA',
                      gsim_logic_tree_file='',
                      source_model_logic_tree_file='',
                      hazard_calculation_id=hc_id)

    def test_31(self):
        # HeresiMiranda2019 with filtered site collection
        self.run_calc(case_31.__file__, 'job.ini',
                      hazard_calculation_id='job_rup.ini',  exports='csv')

    def test_32(self):
        # test discarding ruptures with geojson file
        self.run_calc(case_32.__file__, 'job.ini', exports='csv')
        [f] = export(('ruptures', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/ruptures.csv', f)

    def test_33(self):
        # test Alpha_Shaper in get_joyner_boore_distance
        self.run_calc(case_33.__file__, 'job.ini', exports='csv')
        [f] = export(('avg_gmf', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/avg_gmf.csv', f)

    def test_34(self):
        # a test for Jibson2007BLandslides
        self.run_calc(case_34.__file__, 'job.ini', exports='csv')
        [f] = export(('avg_gmf', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/avg_gmf.csv', f)

    def test_35(self):
        # sampling multiPointSource
        self.run_calc(case_35.__file__, 'job.ini')
        [f] = export(('event_based_mfd', 'csv'), self.calc.datastore)
        self.assertEqualFiles('expected/mfd.csv', f, delta=1E-6)
