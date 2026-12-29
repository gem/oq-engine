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
# OpenQuake is distributed in the hope that it will be useful, but
# WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU
# Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with OpenQuake. If not, see <http://www.gnu.org/licenses/>.

import functools
import os
import shutil
import tempfile
from unittest import mock

import numpy
from scipy import stats

from openquake.baselib import hdf5
from openquake.hazardlib import InvalidFile
from openquake.commonlib import readinput
from openquake.calculators.export import export
from openquake.calculators.getters import MapGetter
from openquake.calculators.tests import CalculatorTestCase
from openquake.calculators.displacement import (
    _surface_ctxs, DisplacementCalculator, explicit_rates, get_stat_curve)
from openquake.hazardlib.stats import mean_curve, std_curve, quantile_curve
from openquake.hazardlib.tom import NegativeBinomialTOM
from openquake.hazardlib.calc.mean_rates import to_probs, to_rates
from openquake.hazardlib import nrml
from openquake.hazardlib.sourceconverter import SourceConverter
from openquake.hazardlib.sourcewriter import write_source_model
from openquake.pfd.primary_surf_rup.mammarella2024 import (
    Mammarella2024PrimarySR)
from openquake.qa_tests_data.pfd import case_1, case_2, case_3, case_4
from openquake.qa_tests_data.pfd import case_5, case_6, case_7, case_8
from openquake.qa_tests_data.pfd import case_9, case_10, case_11

MAMMARELLA = dict(MSR=0, HDD_str='AGG_N', style='normal', dip_sigma=5.,
                  t_d=2., Zs_sigma=2., t_z=2.)

# Annual rates for the two ruptures of case_4 within
# maximum_distance (the third reaches the surface too, but is 19.66
# km away), from the model equations integrated with mpmath
CASE_4_ANNUAL = numpy.array([0.182622518715, 0.182252871092,
                             0.175129447371, 0.111614969651,
                             0.0116108750233])

# fault A of case_10 from 0 to 11 km, with all the hypocentres at 10.8 km
LOWER = ('<lowerSeismoDepth>12.0', '<lowerSeismoDepth>11.0')
DIST = ('<rake>-90.0</rake>', '<rake>-90.0</rake><hypoDepthDist>'
        '<hypoDepth depth="10.8" probability="1.0"/></hypoDepthDist>')


class DisplacementTestCase(CalculatorTestCase):

    def check_case_1(self):
        dstore = self.calc.datastore
        hcurves = dstore['hcurves-rlzs'][:]
        self.assertEqual(hcurves.shape, (1, 1, 1, 5))
        # the site is inside the distributed zone: positive probabilities
        self.assertTrue((hcurves > 0).all())
        stats = dstore['hcurves-stats'][:]
        self.assertEqual(stats.shape[0], 1)  # 1 site
        self.assertTrue((stats > 0).all())
        # per-source mean rates are stored, since disagg_by_src is required
        self.assertIn('mean_rates_by_src', dstore)
        # contexts are built for the float positions at the surface only:
        # 10 of 15 (magnitudes 6.55 and 6.65 also float down dip, 4 + 1
        # buried positions). The surface positions carry the whole rate
        # of their magnitude
        self.assertEqual(int(dstore['source_info'][0]['num_ctxs']), 10)
        # simple faults keep the mesh top edge (no declared trace attached)
        [src] = list(self.calc.csm.src_groups[0])
        rup = next(iter(src.iter_ruptures()))
        self.assertFalse(hasattr(rup.surface, 'original_tor'))
        # the mean curve can be exported as CSV
        [fname] = export(('hcurves/mean', 'csv'), dstore)
        self.assertTrue(os.path.exists(fname))
        with open(fname) as f:
            meta = f.readline()
            header = f.readline()
            row = f.readline().strip()
        self.assertIn("kind='mean'", meta)
        self.assertIn('poe-1.00000e-04', header)
        self.assertEqual(len(row.split(',')), 8)  # lon,lat,depth + 5 levels
        [fname2] = export(('mean_rates_by_src', 'csv'), dstore)
        self.assertTrue(os.path.exists(fname2))
        with open(fname2) as f:
            f.readline()  # metadata
            self.assertEqual(f.readline().split(',')[0], 'source_id')

    def test_case_1(self):
        # as in the classical calculator the curves are probabilities of
        # exceedance in the investigation time and the maps refer to the
        # poes in that time, while mean_rates_by_src stays annual: the
        # 5000-year displacement is the same with 1 and 50 years. This
        # first run (1 year) is also the one checked by check_case_1
        self.run_calc(case_1.__file__, 'job.ini',
                      poes=str(-numpy.expm1(-1 / 5000)))
        self.check_case_1()
        dstore = self.calc.datastore
        curve1 = dstore['hcurves-stats'][0, 0, 0].astype(float)
        hmap1 = dstore['hmaps-stats'][0, 0, 0]
        bysrc1 = dstore['mean_rates_by_src'][:]
        self.assertTrue(0.1 < hmap1[0] < 1.0)  # between two levels
        annual = -numpy.log1p(-curve1)  # one source, one realization
        numpy.testing.assert_allclose(bysrc1[0, 0, :, 0], annual, rtol=1e-5)
        self.run_calc(case_1.__file__, 'job.ini', investigation_time='50',
                      poes=str(-numpy.expm1(-50 / 5000)))
        dstore = self.calc.datastore
        # _rates holds the rates over the investigation time
        numpy.testing.assert_allclose(
            dstore['_rates/rate'][:], 50 * annual[dstore['_rates/lid'][:]],
            rtol=1e-5)
        numpy.testing.assert_allclose(
            dstore['hcurves-stats'][0, 0, 0], -numpy.expm1(-50 * annual),
            rtol=1e-5)
        # the maps interpolate log(poe) between the levels and the poe in
        # 50 years, 1 - exp(-50 rate), is not proportional to the rate:
        # 0.2% here, as in the classical calculator (before, 0 m)
        numpy.testing.assert_allclose(
            dstore['hmaps-stats'][0, 0, 0], hmap1, rtol=5e-3)
        numpy.testing.assert_allclose(
            dstore['mean_rates_by_src'][:], bysrc1, rtol=1e-6)

    def case_4_job(self):
        # case_4 with the P0 of each rupture (its probability of no
        # occurrence) raised to the power 50, as for 50 years
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        job = os.path.join(tmp, 'case_4')
        shutil.copytree(os.path.dirname(case_4.__file__), job)
        with hdf5.File(os.path.join(job, 'ssm.hdf5'), 'r+') as f:
            p0 = f['1/probs_occur'][:, 0] ** 50
            f['1/probs_occur'][:] = numpy.c_[p0, 1 - p0]
        fname = os.path.join(job, 'ssm.xml')
        with open(fname, encoding='utf-8') as f:
            xml = f.read().replace('investigation_time="1.0"',
                                   'investigation_time="50.0"')
        with open(fname, 'w', encoding='utf-8') as f:
            f.write(xml)
        return job

    def test_missing_investigation_time(self):
        params = readinput.get_params(
            os.path.join(os.path.dirname(case_1.__file__), 'job.ini'))
        del params['investigation_time']
        with self.assertRaisesRegex(InvalidFile, 'missing investigation_time'):
            readinput.get_oqparam(params)

    def test_case_2(self):
        # map mode: a region grid with a return period
        self.run_calc(case_2.__file__, 'job.ini')
        dstore = self.calc.datastore
        # characteristic faults carry the declared top edge, so their PFD
        # distances are not distorted by the resampled mesh top edge
        for sg in self.calc.csm.src_groups:
            for src in sg:
                self.assertTrue(hasattr(src.surface, 'original_tor'))
        hmaps = dstore['hmaps-rlzs'][:]
        self.assertEqual(hmaps.shape, (44, 1, 1, 1))  # 44 sites, 1 poe
        self.assertTrue((hmaps > 0).any())
        hstats = dstore['hmaps-stats'][:]
        self.assertEqual(hstats.shape[:2], (44, 4))  # mean + 3 quantiles
        [fname] = export(('hmaps/mean', 'csv'), dstore)
        self.assertTrue(os.path.exists(fname))
        with open(fname) as f:
            meta = f.readline()
            header = f.readline()
        self.assertIn("kind='mean'", meta)
        self.assertTrue(header.startswith('lon,lat,Disp-'))

    def test_case_3(self):
        # two source-model realizations selecting different source models:
        # R = 2 but each source group is active in a single realization.
        # The curves are for 50 years, checked against the annual rates at
        # the end (mean_rates_by_src does not depend on investigation_time)
        self.run_calc(case_3.__file__, 'job.ini', investigation_time='50')
        dstore = self.calc.datastore
        self.assertEqual(self.calc.full_lt.get_num_paths(), 2)
        cmakers = self.calc.csm.get_cmakers()
        active = [len(next(iter(cm.gsims.values()))) for cm in cmakers]
        self.assertEqual(active, [1, 1])  # only 1 of the 2 realizations
        # with R > 1 and individual_rlzs=false only the stats are stored;
        # the individual curves are recomputed from the sparse _rates table
        self.assertIn('_rates', dstore)
        self.assertNotIn('hcurves-rlzs', dstore)
        self.assertIn('hcurves-stats', dstore)
        R = 2
        sids = self.calc.sitecol.sids
        getter = MapGetter([dstore.filename], 0,
                           [numpy.uint32([r]) for r in range(R)], sids, R,
                           self.calc.oqparam)
        hcurve = getter.get_hcurve(sids[0])  # (L, R) probabilities
        # the two sources have different aValues, so the curves differ
        self.assertFalse(numpy.allclose(hcurve[:, 0], hcurve[:, 1]))
        # both sources are exported, each scaled by its realization weight
        [fname] = export(('mean_rates_by_src', 'csv'), dstore)
        with open(fname) as f:
            f.readline()  # metadata
            f.readline()  # header
            rows = [ln.split(',') for ln in f.read().splitlines()]
        self.assertEqual(len(rows), 10)  # 2 sources x 5 displacement levels
        self.assertEqual({r[0] for r in rows}, {'1', '2'})
        [fname2] = export(('hcurves/mean', 'csv'), dstore)
        self.assertTrue(os.path.exists(fname2))
        annual = dstore['mean_rates_by_src'][:].sum(axis=-1, dtype=float)
        numpy.testing.assert_allclose(
            dstore['hcurves-stats'][:, 0], -numpy.expm1(-50 * annual),
            rtol=1E-6)

    def test_case_4(self):
        # a multiFaultSource built from kite sections: the PFD distances
        # come from the multi-surface 'segments' reference line. The
        # ruptures have infer_occur_rates = true over 50 years (case_4_job):
        # their probabilities of no occurrence refer to that time, and the
        # rates inferred from them are annual (#12260)
        self.run_calc(self.case_4_job(), 'job.ini', investigation_time='50')
        dstore = self.calc.datastore
        hcurves = dstore['hcurves-rlzs'][:]
        self.assertEqual(hcurves.shape, (1, 1, 1, 5))
        self.assertTrue((hcurves > 0).all())
        # 3 ruptures, all at the surface, but the third (Mw 5.2, west
        # section) is 19.66 km away, beyond the maximum_distance of 10 km
        self.assertEqual(int(dstore['source_info'][0]['num_ctxs']), 2)
        # the section trace runs E-W at lat 45.0; the site sits on it, so
        # rtor ~ 0 while x/L is the GC2 position on the raw segmentation
        csm = self.calc.csm
        cmaker = csm.get_cmakers()[0]
        [src] = list(csm.src_groups[0])
        ctxs = list(cmaker.get_ctxs(src, self.calc.sitecol))
        self.assertEqual(len(ctxs), 2)
        single, multi = ctxs  # mag 5 (1 section), mag 6 (2 sections)
        self.assertAlmostEqual(float(single.rtor[0]), 0.0303, places=3)
        self.assertAlmostEqual(float(single.x_l[0]), 0.51728, places=4)
        self.assertAlmostEqual(float(single.length[0]), 38.0, places=1)
        # the 2-section rupture spans both kites (no gap bridging)
        self.assertAlmostEqual(float(multi.x_l[0]), 0.25425, places=4)
        self.assertAlmostEqual(float(multi.length[0]), 77.313, places=2)
        annual = CASE_4_ANNUAL
        numpy.testing.assert_allclose(
            dstore['mean_rates_by_src'][0, 0, :, 0], annual, rtol=1e-6)
        # 0.440406 at 1 m (before #12260, 1.0)
        numpy.testing.assert_allclose(
            dstore['hcurves-rlzs'][0, 0, 0], -numpy.expm1(-50 * annual),
            rtol=1e-6)

    def test_case_4_tagged_fragment(self):
        # A filter for 1 must reach 1:17@A. Its rates belong to 1@A.
        bs = 'branchSetID="bs_1_primary_surf_rup"'
        dest = self.copy_case(case_4, {
            'ssm.xml': [('id="1" name="Test1"/>',
                         'id="1:17" name="Test1"><faults>'
                         '<fault tag="A" indexes="0"/>'
                         '</faults></multiFaultSource>')],
            'pfd_logic_tree.xml': [(bs, bs + ' applyToSources="1"')]})
        with hdf5.File(os.path.join(dest, 'ssm.hdf5'), 'r+') as f:
            f.move('1', '1:17')
        self.run_calc(dest, 'job.ini')
        dstore = self.calc.datastore
        by_src = dstore['mean_rates_by_src']
        idx = list(by_src.src_id).index('1@A')
        rates = -numpy.log1p(-dstore['hcurves-stats'][0, 0, 0])
        numpy.testing.assert_allclose(rates, CASE_4_ANNUAL, rtol=1e-6)
        numpy.testing.assert_allclose(
            by_src.array[0, 0, :, idx], rates, rtol=1e-6)

    def test_case_5(self):
        # a heavy CSV-backed model (Kuehn2024PrimaryFD, aggregate definition)
        # in the logic tree, on a floating simple fault. The expected rates
        # are the output of this job. They agree within 1e-7 with the sum
        # of ten runs of the calculator before the down-dip collapse, one
        # per magnitude bin, each multiplied by its number of positions
        # down dip (10 for Mw 6.55, 5 for Mw 6.65, 1 above): those two
        # magnitudes kept only 1/10 and 1/5 of their rate, on top of
        # P(SR | m), so the rates are now 43% higher than the ones pinned
        # here before at the lowest level, and 10% higher at the highest.
        self.run_calc(case_5.__file__, 'job.ini')
        dstore = self.calc.datastore
        hcurves = dstore['hcurves-rlzs'][0, 0, 0, :]
        self.assertEqual(hcurves.shape, (18,))
        expected = numpy.array([
            1.58460233e-02, 1.58384051e-02, 1.58030409e-02, 1.57512520e-02,
            1.56937167e-02, 1.55008147e-02, 1.52200768e-02, 1.48563674e-02,
            1.44919800e-02, 1.37831867e-02, 1.18966578e-02, 9.89270490e-03,
            7.98811670e-03, 6.54683355e-03, 1.79177476e-03, 6.37581921e-04,
            2.14697502e-04, 8.51113073e-05])
        # hcurves store exceedance probabilities over investigation_time=1;
        # oq-pfdha's csv reports annual rates, so compare in rate space
        rates = -numpy.log1p(-hcurves)
        numpy.testing.assert_allclose(rates, expected, rtol=1e-4)
        self.assertTrue((hcurves > 0).all())

    def test_case_6(self):
        # IAEA Kumamoto: Chiou2025PrimaryFD x WC1993PrimarySR on a
        # strike-slip characteristicFaultSource; pinned to oq-pfdha's IAEA
        # computed curve
        self.run_calc(case_6.__file__, 'job.ini')
        dstore = self.calc.datastore
        rates = -numpy.log1p(-dstore['hcurves-rlzs'][0, 0, 0, :])
        expected = numpy.array([
            1.317754e-04, 1.315741e-04, 1.304114e-04, 1.287301e-04,
            1.269146e-04, 1.210404e-04, 1.128484e-04, 1.028074e-04,
            9.343359e-05, 7.719933e-05, 4.533372e-05, 2.469248e-05,
            1.304857e-05, 7.570827e-06, 4.378482e-07, 7.455173e-08,
            1.480967e-08, 4.191597e-09])
        numpy.testing.assert_allclose(rates, expected, rtol=1e-3)

    def test_case_7(self):
        # IAEA Le Teil: Lavrentiadis2023PrimaryFD_principal with a fixed
        # case-specific P_sr; the last levels underflow to 0 in the stored
        # single-precision poes, hence the tiny atol
        self.run_calc(case_7.__file__, 'job.ini')
        dstore = self.calc.datastore
        rates = -numpy.log1p(-dstore['hcurves-rlzs'][0, 0, 0, :])
        expected = numpy.array([
            2.754624e-05, 2.747966e-05, 2.725665e-05, 2.697595e-05,
            2.668124e-05, 2.572885e-05, 2.436464e-05, 2.260835e-05,
            2.086963e-05, 1.760204e-05, 1.015664e-05, 4.751256e-06,
            1.844652e-06, 7.297981e-07, 8.930973e-10, 2.613507e-12,
            3.724419e-15, 9.250608e-18])
        numpy.testing.assert_allclose(
            rates, expected, rtol=1e-3, atol=1e-12)

    def test_case_8(self):
        # IAEA Norcia: the combined Visini et al. (2025) distributed
        # pipeline (Takao2013PrimaryFD + Visini2025SecondarySR/FD, case3);
        # the checked-in IAEA computed csv was stale, so the expected
        # values come from a fresh oq-pfdha run of job_distributed_V24
        self.run_calc(case_8.__file__, 'job.ini')
        dstore = self.calc.datastore
        rates = -numpy.log1p(-dstore['hcurves-rlzs'][0, 0, 0, :])
        expected = numpy.array([
            5.266179186494684e-08, 5.266179186494684e-08,
            5.19298383624369e-08, 4.925340140048624e-08,
            4.5825476691286254e-08, 3.5788861736968006e-08,
            2.592424026375021e-08, 1.8045927372692255e-08,
            1.3086730752261963e-08, 7.538262169245839e-09,
            2.1811511322876093e-09, 6.508022191776344e-10,
            1.8156728523808872e-10, 4.976263365293209e-11,
            0.0, 0.0, 0.0, 0.0])
        numpy.testing.assert_allclose(
            rates, expected, rtol=1e-4, atol=1e-14)

    def by_src(self):
        # mean annual rates per source at its own on-trace site, (2, L1)
        rates = self.calc.datastore['mean_rates_by_src'][:]  # N, M, L1, S
        return numpy.array([rates[0, 0, :, 0], rates[1, 0, :, 1]])

    def test_case_10(self):
        # P(SR | m) is counted once. Two simple faults, 24 km long, with
        # a single magnitude and ruptures as long as the fault, so that
        # they float down dip only: all the positions share the same
        # top edge, the trace. The hazard on the trace must then be the
        # one of the characteristic twins (same geometry, same MFD),
        # whatever the mesh; before, the engine kept the rate of the only
        # position at the surface, i.e. the rate times 1 / n_down_dip
        # (1/6 and 1/12 at 2 km, 1/10 and 1/24 at 1 km).
        self.run_calc(case_10.__file__, 'job_char.ini')
        char = self.by_src()
        self.run_calc(case_10.__file__, 'job.ini')
        float2 = self.by_src()
        # one context per fault: the top position, with the whole rate
        info = self.calc.datastore['source_info'][:]
        self.assertEqual(list(info['num_ctxs']), [1, 1])
        self.assertEqual(list(info['num_ruptures']), [6, 12])
        self.run_calc(case_10.__file__, 'job.ini',
                      rupture_mesh_spacing='1.0')
        float1 = self.by_src()
        info = self.calc.datastore['source_info'][:]
        self.assertEqual(list(info['num_ruptures']), [10, 24])
        numpy.testing.assert_allclose(float2, char, rtol=1e-4)
        numpy.testing.assert_allclose(float1, float2, rtol=1e-6)
        # anchor, computed outside the engine from the equations (mpmath),
        # with P(SR) = 1: rate * P(D > d | M, x/L = 0.5), Youngs et al.
        # (2003) AD with the Wells and Coppersmith (1994) normal-faulting
        # AD, +-6 sigma
        numpy.testing.assert_allclose(float2, [
            [9.99892804888e-4, 9.93133196095e-4, 7.87105386696e-4,
             2.58569899012e-4, 9.2369275508e-5],
            [4.9998599346e-4, 4.99045302209e-4, 4.5772198666e-4,
             2.55614660036e-4, 1.34308196522e-4]], rtol=2e-5)
        # P(SR) is applied once: with 0.3 the annual rates are 0.3 times
        pfd = 'pfd_logic_tree.xml'
        job = self.case_10_copy(
            {pfd: (pfd, [('value = 1.0', 'value = 0.3')])})
        self.run_calc(job, 'job.ini')
        numpy.testing.assert_allclose(self.by_src(), 0.3 * float2, rtol=1e-6)

    def case_10_copy(self, edits, count=-1):
        # a copy of case_10; edits maps the files to write to the file
        # they are made from and the replacements of text, in order
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        job = os.path.join(tmp, 'case_10')
        shutil.copytree(os.path.dirname(case_10.__file__), job)
        for fname, (base, replacements) in edits.items():
            with open(os.path.join(job, base), encoding='utf-8') as f:
                text = f.read()
            for old, new in replacements:
                self.assertIn(old, text)
                text = text.replace(old, new, count)
            with open(os.path.join(job, fname), 'w', encoding='utf-8') as f:
                f.write(text)
        return job

    def test_case_10_hypocentral_depths(self):
        # fault A from 0 to 11 km with all the hypocentres at 10.8 km: no
        # floating rupture has its hypocentre there, so counting its
        # ruptures with the depths raises an error. The depths are removed
        # when the XML is converted, so the results are the ones without
        # them, including with source sampling (splitting by magnitude).
        sm = 'source_model.xml'
        mags = [('1.0E-3</occurRates>', '1.0E-3 5.0E-4</occurRates>')]
        checks = {'plain': ([], None, 'A'),
                  'sampled': (mags, {'OQ_SAMPLE_SOURCES': '0.5'}, 'A')}
        refs = {name: self.check_depths(
            {sm: (sm, edits + [LOWER])}, {sm: (sm, edits + [LOWER, DIST])},
            env, src_id) for name, (edits, env, src_id) in checks.items()}
        # sampled: B dropped
        self.assertEqual(list(refs['sampled'][0]), [b'A'])

    def test_case_10_hypocentral_depths_branches(self):
        # the depths only in the second of two source models: the two
        # copies of A must have the same ID, to which the PFD model is
        # assigned (otherwise they become A!b_sm and A!b2 and the hazard
        # at the site of A is zero)
        sm, smlt, pfd = ('source_model.xml', 'source_model_logic_tree.xml',
                         'pfd_logic_tree.xml')
        branch = ('<logicTreeBranch branchID="b2"><uncertaintyModel>b2.xml'
                  '</uncertaintyModel><uncertaintyWeight>0.5'
                  '</uncertaintyWeight></logicTreeBranch>')
        weight = ('1.0</uncertaintyWeight>', '0.5</uncertaintyWeight>')
        trees = {
            smlt: (smlt, [weight, ('</logicTreeBranchSet>',
                                   branch + '</logicTreeBranchSet>')]),
            pfd: (pfd, [('uncertaintyType="fdhaPrimaryFDModel"',
                         'uncertaintyType="fdhaPrimaryFDModel" '
                         'applyToSources="A B"')])}
        ref = self.check_depths(
            {sm: (sm, [LOWER]), 'b2.xml': (sm, []), **trees},
            {sm: (sm, [LOWER]), 'b2.xml': (sm, [DIST]), **trees})
        self.assertEqual(list(ref[0]), [b'A', b'B'])
        self.assertTrue((ref[4] > 0).all())  # mean curves at both sites

    def check_depths(self, edits, depths, env=None, src_id=None):
        # the run with the depths gives the results of the run without;
        # with src_id, the source model is read by a single task, in this
        # process, and the warning for that source is checked
        ref = self.depth_outputs(self.case_10_copy(edits, count=1), env)
        job = self.case_10_copy(depths, count=1)
        if src_id:
            with self.assertLogs(level='WARNING') as logs:
                out = self.depth_outputs(job, env)
            self.assertEqual(sum(
                'Source %s: hypoDepthDist is not used' % src_id in msg
                for msg in logs.output), 1)
        else:
            out = self.depth_outputs(job, env)
        for got, exp in zip(out, ref):
            numpy.testing.assert_array_equal(got, exp)
        self.assertTrue((ref[3][0, 0, :, 0] > 0).all())  # A at its site
        return ref

    def depth_outputs(self, job, env):
        # the source IDs and numbers of ruptures (also the ones stored for
        # a mutex group), the rates by source and the mean hazard curves
        with mock.patch.dict(os.environ, env or {}):
            self.run_calc(job, 'job.ini')
        dstore = self.calc.datastore
        info = dstore['source_info'][:]
        mutex = dstore['src_mutex']['num_ruptures'][:] if (
            'src_mutex' in dstore) else []
        return (info['source_id'], info['num_ruptures'], mutex,
                dstore['mean_rates_by_src'][:], dstore['hcurves-stats'][:])

    def test_case_10_kite(self):
        # the same faults as kite sources (built from the simple fault
        # geometry): at 1 km they have the same positions along strike as
        # the simple faults, but more positions down dip (140 and 48
        # ruptures instead of 80 and 24), so the rates are the same only
        # if all the positions down dip are counted
        sm = 'source_model.xml'
        ratio = ('<ruptAspectRatio>10.0', '<ruptAspectRatio>2.0')
        job = self.case_10_copy({sm: (sm, [ratio])})
        self.run_calc(job, 'job.ini', rupture_mesh_spacing='1.0')
        simple = self.by_src()
        nrup = self.calc.datastore['source_info']['num_ruptures'][:]
        job = self.case_10_copy(
            {sm: (sm, [ratio, ('simpleFaultSource', 'kiteFaultSource')])})
        self.run_calc(job, 'job.ini', rupture_mesh_spacing='1.0')
        info = self.calc.datastore['source_info'][:]
        self.assertEqual(list(nrup), [80, 24])
        self.assertEqual(list(info['num_ruptures']), [140, 48])
        numpy.testing.assert_allclose(self.by_src(), simple, rtol=1e-6)
        self.assertTrue((simple > 0).all())

    def test_case_10_mammarella(self):
        # P(SR | m) comes from the model of the branch only. Mammarella
        # et al. (2024) leaves the geometry to the sources, so each fault
        # gets the probability for its declared dip and lower seismogenic
        # depth (A: 60 degrees and 12 km, B: 35 degrees and 20 km), whatever
        # the mesh, whose bottom misses them
        model = Mammarella2024PrimarySR(**MAMMARELLA)
        p_a = model.get_prob(6.0, dip_mu=60., Zs_mu=12.)
        p_b = model.get_prob(6.5, dip_mu=35., Zs_mu=20.)
        self.assertGreater(abs(p_a - p_b), 0.05)
        for mesh in ('2.0', '1.0'):
            self.run_calc(case_10.__file__, 'job.ini',
                          rupture_mesh_spacing=mesh)
            psr1 = self.by_src()
            self.run_calc(case_10.__file__, 'job.ini',
                          rupture_mesh_spacing=mesh,
                          pfd_logic_tree_file='pfd_logic_tree_mammarella.xml')
            numpy.testing.assert_allclose(
                self.by_src() / psr1, [[p_a] * 5, [p_b] * 5], rtol=1e-5)

        # the kite twins of the faults (as in test_case_10_kite) keep their
        # simple geometry, hence the same probabilities (from their sampled
        # profiles they would be 12.25 and 20.28 km deep at 1 km, and the
        # dip of the kite mesh differs from the declared one by 1e-4
        # degrees, which moves the numerical integration of the model by up
        # to 0.5%)
        sm = 'source_model.xml'
        job = self.case_10_copy({sm: (sm, [
            ('<ruptAspectRatio>10.0', '<ruptAspectRatio>2.0'),
            ('simpleFaultSource', 'kiteFaultSource')])})
        self.run_calc(job, 'job.ini', rupture_mesh_spacing='1.0')
        psr1 = self.by_src()
        self.run_calc(job, 'job.ini', rupture_mesh_spacing='1.0',
                      pfd_logic_tree_file='pfd_logic_tree_mammarella.xml')
        numpy.testing.assert_allclose(
            self.by_src() / psr1, [[p_a] * 5, [p_b] * 5], rtol=1e-5)

    def test_case_10_kite_geometry(self):
        # the depth given to Mammarella et al. (2024) by the kite geometries:
        # fault C is a characteristic kite surface whose profiles end at 15,
        # 12, 9 and 6 km (its mesh is padded with NaNs and reaches 11.3 km
        # at 2 km), fault D a kite fault declared with a simple geometry
        # (lower seismogenic depth 12 km, which its sampled profiles miss:
        # 10.5 km at 4 km; dip 60). Both must use the declared geometry
        model = Mammarella2024PrimarySR(**MAMMARELLA)
        for mesh in ('2.0', '4.0'):
            self.run_calc(case_10.__file__, 'job_kite.ini',
                          rupture_mesh_spacing=mesh,
                          pfd_logic_tree_file='pfd_logic_tree.xml')
            psr1 = self.by_src()
            self.assertTrue((psr1 > 0).all())
            self.run_calc(case_10.__file__, 'job_kite.ini',
                          rupture_mesh_spacing=mesh)
            [char, _kite] = self.calc.csm.src_groups[0]
            p_c = model.get_prob(6.0, dip_mu=char.surface.get_dip(),
                                 Zs_mu=15.)
            p_d = model.get_prob(5.7, dip_mu=60., Zs_mu=12.)
            numpy.testing.assert_allclose(
                self.by_src() / psr1, [[p_c] * 5, [p_d] * 5], rtol=1e-5)
            kite = self.by_src()

            # written by the engine and read again, fault D keeps its simple
            # geometry, hence its hazard (written as the profiles sampled
            # from it, it would be 12.2 km deep at 2 km, 10.5 km at 4 km)
            self.run_calc(self.write_and_read(mesh), 'job_kite.ini',
                          rupture_mesh_spacing=mesh)
            rates = self.calc.datastore['mean_rates_by_src'][1, 0, :, 0]
            numpy.testing.assert_allclose(rates, kite[1], rtol=1e-9)

            # the ruptures of fault C given one by one, plus a copy of the
            # first one after the second: each one keeps its ID and has its
            # declared depth, the 15 km of the profiles of the padded kite
            # surface (its mesh bottom is NaN, for which Mammarella et al.
            # would ask for a depth) and the 12 km of a simple geometry (its
            # mesh reaches 10.4 km at 4 km); a rupture is identified by its
            # probability of occurrence.
            self.run_calc(self.explicit_copy(), 'job_kite.ini',
                          rupture_mesh_spacing=mesh,
                          source_model_logic_tree_file=(
                              'source_model_logic_tree_explicit.xml'))
            self.assertTrue(numpy.isfinite(
                self.calc.datastore['mean_rates_by_src'][:]).all())
            [[explicit]] = self.calc.csm.src_groups
            [cmaker] = self.calc.csm.get_cmakers()
            ctxs = _surface_ctxs(explicit, cmaker, self.calc.sitecol, .01)
            got = {(round(prob, 6), zbot) for ctx in ctxs
                   for prob, zbot in zip(ctx.probs_occur[:, 1], ctx.zbot)}
            self.assertEqual(got, {(.001, 15.), (.002, 12.), (.003, 15.)})
            # with a source ID, the contexts keep the rupture IDs
            explicit.id, explicit.offset = 7, 41
            ctxs = _surface_ctxs(explicit, cmaker, self.calc.sitecol, .01)
            got = {(round(prob, 6), rup_id) for ctx in ctxs
                   for prob, rup_id in zip(ctx.probs_occur[:, 1], ctx.rup_id)}
            self.assertEqual(got, {(.001, 41), (.002, 42), (.003, 43)})

    def write_and_read(self, mesh):
        # a copy of case_10 whose kite source model is fault D written by
        # write_source_model (a characteristic kite surface is written as
        # profiles without a kiteSurface, which cannot be read)
        job = self.case_10_copy({})
        fname = os.path.join(job, 'source_model_kite.xml')
        [smodel] = nrml.read_source_models(
            [fname], SourceConverter(1., float(mesh), width_of_mfd_bin=.1))
        [group] = smodel.src_groups
        group.sources = [src for src in group if src.source_id == 'D']
        write_source_model(fname, smodel)
        return job

    def explicit_copy(self):
        # case_10 with a third explicit rupture, a copy of the first one
        sm = 'source_model_explicit.xml'
        with open(os.path.join(os.path.dirname(case_10.__file__), sm),
                  encoding='utf-8') as f:
            text = f.read()
        start = text.index('        <multiPlanesRupture')
        end = text.index('</multiPlanesRupture>') + len(
            '</multiPlanesRupture>\n')
        third = text[start:end].replace('0.999 0.001', '0.997 0.003')
        return self.case_10_copy({sm: (sm, [(
            '</simpleFaultRupture>\n',
            '</simpleFaultRupture>\n' + third)])})

    def test_case_10_pinned_geometry_warning(self):
        # The branch pins only the dip of A. The warning names the branch,
        # model and value and respects the scope of the override: A gets
        # the probability for a dip of 75 degrees and its own depth, B the
        # same rates as with the same scoped tree without the pin
        pfd = 'pfd_logic_tree_mammarella.xml'
        pin = ('MSR = 0', 'MSR = 0\n          dip_mu = 75.0')
        # Keep an independent, unpinned Mammarella branch for B.
        with open(os.path.join(os.path.dirname(case_10.__file__), pfd),
                  encoding='utf-8') as f:
            tree = f.read()
        end = '</logicTreeBranchSet>'
        start = tree.index('<logicTreeBranchSet')
        block = tree[start:tree.index(end) + len(end)]
        key = 'branchSetID="bs_psr"'
        a = block.replace(key, key + ' applyToSources="A"')
        a = a.replace('"PSR"', '"PSR_A"')
        b = block.replace(key, 'branchSetID="bs_b" applyToSources="B"')
        job = self.case_10_copy({
            'pinned.xml': (pfd, [(block, a.replace(*pin) + b)]),
            'scoped.xml': (pfd, [(block, a + b)])})
        self.run_calc(job, 'job.ini')
        psr1 = self.by_src()
        rates = {}
        for lt, expected in [('pinned.xml', 1), ('scoped.xml', 0)]:
            with self.assertLogs(level='WARNING') as cm:
                self.run_calc(job, 'job.ini', pfd_logic_tree_file=lt)
            rates[lt] = self.by_src()
            found = [msg for msg in cm.output
                     if 'Mammarella2024PrimarySR' in msg and 'dip_mu' in msg]
            self.assertEqual(len(found), expected, cm.output)
            if expected:
                self.assertIn('PSR_A', found[0])
                self.assertIn('dip_mu=75.0', found[0])
                self.assertIn('on matching sources', found[0])
                self.assertNotIn('depth', found[0])
        model = Mammarella2024PrimarySR(**MAMMARELLA)
        numpy.testing.assert_allclose(
            rates['pinned.xml'][0] / psr1[0],
            [model.get_prob(6.0, dip_mu=75., Zs_mu=12.)] * 5, rtol=1e-5)
        numpy.testing.assert_allclose(
            rates['scoped.xml'][0] / psr1[0],
            [model.get_prob(6.0, dip_mu=60., Zs_mu=12.)] * 5, rtol=1e-5)
        numpy.testing.assert_array_equal(
            rates['pinned.xml'][1], rates['scoped.xml'][1])
        numpy.testing.assert_allclose(
            rates['scoped.xml'][1] / psr1[1],
            [model.get_prob(6.5, dip_mu=35., Zs_mu=20.)] * 5, rtol=1e-5)

    def test_case_10_mammarella_complex(self):
        # Same trace as A, with the bottom edge descending from 15 to 17 km.
        job = self.case_10_copy({})
        path = os.path.join(job, 'source_model.xml')
        with open(path, encoding='utf-8') as f:
            xml = f.read()
        xml = xml.replace('simpleFaultSource', 'complexFaultSource', 2)
        top = '10.0 45.0 0.0 10.0 45.2158372 0.0'
        bot = '10.13 45.0 15.0 10.13 45.2158372 17.0'
        edge = ('<fault{0}Edge><gml:LineString><gml:posList>{1}</gml:posList>'
                '</gml:LineString></fault{0}Edge>')
        with open(path, 'w', encoding='utf-8') as f:
            f.write(xml.split('<simpleFaultGeometry>', 1)[0] +
                    '<complexFaultGeometry>' + edge.format('Top', top) +
                    edge.format('Bottom', bot) + '</complexFaultGeometry>' +
                    xml.split('</simpleFaultGeometry>', 1)[1])
        for tree in ('pfd_logic_tree.xml', 'pfd_logic_tree_mammarella.xml'):
            self.run_calc(job, 'job.ini', pfd_logic_tree_file=tree,
                          complex_fault_mesh_spacing='2.0')
            if tree == 'pfd_logic_tree.xml':
                unit = self.by_src()[0]
        [cm] = self.calc.csm.get_cmakers()
        a = next(s for s in self.calc.csm.get_sources() if s.source_id == 'A')
        [ctx] = _surface_ctxs(a, cm, self.calc.sitecol, .01)
        numpy.testing.assert_array_equal(ctx.zbot, 17.)
        p = Mammarella2024PrimarySR(**MAMMARELLA).get_prob(
            6., dip_mu=ctx.dip[0], Zs_mu=17.)
        self.assertTrue((unit > 0).all())
        numpy.testing.assert_allclose(self.by_src()[0] / unit, p, rtol=1e-5)

    def test_case_4_mammarella(self):
        # Isolate the two-section rupture. Taper the first section.
        job = self.case_4_job()
        path = os.path.join(job, 'sections.xml')
        with open(path, encoding='utf-8') as f:
            xml = f.read().replace('45.5 10.0', '45.15 15.0', 1)
            xml = xml.replace('45.5 10.0', '45.06 6.0', 1)
        middle = ('<profile><gml:LineString><gml:posList>'
                  '10.25 45.0 0.0 10.25 45.12 12.0'
                  '</gml:posList></gml:LineString></profile>')
        xml = xml.replace('</profile>', '</profile>' + middle, 1)
        with open(path, 'w', encoding='utf-8') as f:
            f.write(xml.replace('45.5 10.0', '45.15 20.0'))
        with hdf5.File(os.path.join(job, 'ssm.hdf5'), 'r+') as f:
            group = f['1']
            for name in list(group):
                value = group[name][1:2]  # Mw 6, sections 0 and 1
                del group[name]
                group[name] = value
        for tree in ('pfd_logic_tree.xml', 'pfd_logic_tree_mammarella.xml'):
            shutil.copy(os.path.join(os.path.dirname(case_10.__file__), tree),
                        job)
            self.run_calc(job, 'job.ini', investigation_time='50',
                          pfd_logic_tree_file=tree)
            rates = self.calc.datastore['mean_rates_by_src'][0, 0, :, 0]
            if tree == 'pfd_logic_tree.xml':
                unit = rates
        [src] = self.calc.csm.get_sources()
        [cm] = self.calc.csm.get_cmakers()
        [ctx] = _surface_ctxs(src, cm, self.calc.sitecol, .01)
        sections = src.get_sections()
        self.assertTrue(numpy.isnan(sections[0].mesh.depths).any())
        areas = numpy.array([s.get_area() for s in sections])
        depths = [numpy.nanmax(s.mesh.depths) for s in sections]
        numpy.testing.assert_allclose(
            ctx.zbot, areas @ depths / areas.sum(), rtol=1e-6)
        p = Mammarella2024PrimarySR(**MAMMARELLA).get_prob(
            6., dip_mu=ctx.dip[0], Zs_mu=ctx.zbot[0])
        self.assertTrue((unit > 0).all())
        numpy.testing.assert_allclose(rates / unit, p, rtol=1e-5)

    def copy_case(self, case, replacements):
        # a copy of the case, with the replacements {file name: [(old, new)]}
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        dest = os.path.join(tmp, os.path.basename(os.path.dirname(
            case.__file__)))
        shutil.copytree(os.path.dirname(case.__file__), dest)
        for fname, pairs in replacements.items():
            path = os.path.join(dest, fname)
            with open(path, encoding='utf-8') as f:
                text = f.read()
            for old, new in pairs:
                self.assertIn(old, text)
                text = text.replace(old, new)
            with open(path, 'w', encoding='utf-8') as f:
                f.write(text)
        return dest

    def test_case_9(self):
        # case_1 with twelve abGRAbsolute source-model branches of unequal
        # weight: an a-value shift scales all the rates by 10**da, so the
        # mean must be sum(w_k * 10**da_k) times the case_1 curve (before,
        # the uncertainties were not applied: 27% lower)
        self.run_calc(case_1.__file__, 'job.ini')
        ref = -numpy.log1p(-self.calc.datastore['hcurves-stats'][0, 0, 0])
        self.run_calc(case_9.__file__, 'job.ini')
        rates = -numpy.log1p(-self.calc.datastore['hcurves-stats'][0, 0, 0])
        weights = numpy.arange(1, 13) / 78.
        shifts = 0.05 * (numpy.arange(1, 13) - 6)
        factor = (weights * 10 ** shifts).sum()
        numpy.testing.assert_allclose(rates, factor * ref, rtol=1e-4)

    def test_case_11(self):
        # source "3" with two MFDs (rates 1 and 2, weights 0.75 and 0.25),
        # given by an abMaxMagAbsolute branch set as "oq check_input
        # --optimize" writes two source-model files with the same source:
        # the PFD branch sets with applyToSources="3" apply to it, and the
        # rates by source are stored under "3" (before, the uncertainty was
        # ignored: 1 times case_1)
        self.run_calc(case_1.__file__, 'job.ini')
        ref = -numpy.log1p(-self.calc.datastore['hcurves-stats'][0, 0, 0])
        self.run_calc(case_11.__file__, 'job.ini')
        rates = -numpy.log1p(-self.calc.datastore['hcurves-stats'][0, 0, 0])
        numpy.testing.assert_allclose(rates, 1.25 * ref, rtol=1e-5)
        by_src = self.calc.datastore['mean_rates_by_src']
        self.assertEqual(list(by_src.src_id), ['3'])
        numpy.testing.assert_allclose(
            by_src.array[0, 0, :, 0], rates, rtol=1e-5)

    def test_case_10_colon_convention(self):
        # by the colon convention of the engine the sources "fault:17" and
        # "fault:18" are fragments of the source "fault", which is what the
        # logic trees refer to: applyToSources="fault" applies to both. With
        # P(SR) = 0.5, a branch set that did not apply would give 1
        half = ('value = 1.0', 'value = 0.5')
        self.run_calc(self.copy_case(case_10, {
            'pfd_logic_tree.xml': [half]}), 'job.ini')
        ref = self.calc.datastore['hcurves-stats'][:, 0]
        rename = [('id="A"', 'id="fault:17"'), ('id="B"', 'id="fault:18"')]
        bset = 'branchSetID="bs_psr"'
        dest = self.copy_case(case_10, {
            'source_model.xml': rename,
            'pfd_logic_tree.xml': [
                half, (bset, bset + ' applyToSources="fault"')]})
        self.run_calc(dest, 'job.ini')
        numpy.testing.assert_allclose(
            self.calc.datastore['hcurves-stats'][:, 0], ref, rtol=1e-6)
        # add_bangs gives both fragments a branch suffix. Their rates
        # must still be stored under the one source name.
        by_src = self.calc.datastore['mean_rates_by_src']
        self.assertEqual(list(by_src.src_id), ['fault'])
        numpy.testing.assert_allclose(
            by_src.array[..., 0], -numpy.log1p(-ref), rtol=1e-6)
        # a fragment cannot be addressed on its own, as in the source model
        # logic tree, and a source that does not exist is an error
        for src_id, msg in [('fault:17', 'colon convention'),
                            ('faultX', 'no such source')]:
            dest = self.copy_case(case_10, {
                'source_model.xml': rename,
                'pfd_logic_tree.xml': [
                    (bset, bset + ' applyToSources="%s"' % src_id)]})
            with self.assertRaises(InvalidFile) as ctx:
                self.run_calc(dest, 'job.ini')
            self.assertIn(msg, str(ctx.exception))

    def test_case_10_nonnumeric_colon(self):
        # A non-numeric colon stays in the source column name. Each
        # fault contributes only at its own site in this one-year job.
        dest = self.copy_case(case_10, {'source_model.xml': [
            ('id="A"', 'id="a"'), ('id="B"', 'id="a:b"')]})
        self.run_calc(dest, 'job.ini')
        dstore = self.calc.datastore
        self.assertEqual(list(dstore['mean_rates_by_src'].src_id),
                         ['a', 'a:b'])
        rates = -numpy.log1p(-dstore['hcurves-stats'][:, 0, 0])
        numpy.testing.assert_allclose(self.by_src(), rates, rtol=1e-6)

    def test_case_10_single_source_filters(self):
        # a job restricted to source A (source_id) with a branch set for B:
        # applyToSources names a source of the whole model, so B is valid,
        # also in another file than A, and A gets the same curve as in the
        # job with both sources, while a misspelled ID is still an error
        bset = 'branchSetID="bs_psr"'
        dest = self.copy_case(case_10, {
            'pfd_logic_tree.xml': [(bset, bset + ' applyToSources="B"')],
            'source_model_logic_tree.xml': [
                ('>source_model.xml<', '>source_model.xml b.xml<')]})
        fname = os.path.join(dest, 'source_model.xml')
        with open(fname, encoding='utf-8') as f:
            text = f.read()
        i = text.index('<simpleFaultSource id="B"')
        j = text.index('</sourceGroup>')
        with open(fname, 'w', encoding='utf-8') as f:
            f.write(text[:i] + text[j:])
        with open(os.path.join(dest, 'b.xml'), 'w', encoding='utf-8') as f:
            f.write(text[:text.index('<simpleFaultSource id="A"')] +
                    text[i:])
        self.run_calc(dest, 'job.ini')
        both = self.calc.datastore['hcurves-stats'][0, 0]
        self.run_calc(dest, 'job.ini', source_id='A')
        numpy.testing.assert_allclose(
            self.calc.datastore['hcurves-stats'][0, 0], both, rtol=1e-6)
        bad = self.copy_case(case_10, {'pfd_logic_tree.xml': [
            (bset, bset + ' applyToSources="Bx"')]})
        with self.assertRaises(InvalidFile) as ctx:
            self.run_calc(bad, 'job.ini', source_id='A')
        self.assertIn('no such source', str(ctx.exception))

    def test_case_10_two_groups(self):
        # a non-parametric source and a parametric one in the same
        # sourceGroup make two groups of the same tectonic region, with one
        # context maker: both groups must get it (before, IndexError)
        self.run_calc(case_10.__file__, 'job_kite.ini')
        kite = self.by_src()
        fname = os.path.join(os.path.dirname(case_10.__file__),
                             'source_model_kite.xml')
        with open(fname, encoding='utf-8') as f:
            text = f.read()
        fault_d = text[text.index('<kiteFaultSource id="D"'):
                       text.index('</sourceGroup>')]
        dest = self.copy_case(case_10, {'source_model_explicit.xml': [
            ('</sourceGroup>', fault_d + '</sourceGroup>')]})
        self.run_calc(dest, 'job_kite.ini', source_model_logic_tree_file=(
            'source_model_logic_tree_explicit.xml'))
        self.assertEqual(len(self.calc.csm.src_groups), 2)
        self.assertTrue((self.by_src()[0] > 0.).all())
        numpy.testing.assert_allclose(self.by_src()[1], kite[1], rtol=1e-9)

    def test_case_10_single_event(self):
        # Isolate one non-parametric surface rupture. Neither its PMF nor
        # its conditional probability should be rescaled to one year.
        def run(probs):
            job = self.copy_case(case_10, {'source_model_explicit.xml': [
                ('investigation_time="1.0"', 'investigation_time="50.0"'),
                ('0.999 0.001', '1 0'), ('0.998 0.002', probs)]})
            self.run_calc(job, 'job_kite.ini', investigation_time='50',
                          source_model_logic_tree_file=(
                              'source_model_logic_tree_explicit.xml'))
            ds = self.calc.datastore
            return (ds['hcurves-rlzs'][0, 0, 0].astype(float),
                    ds['mean_rates_by_src'][0, 0, :, 0])

        q, _ = run('0 1')
        self.assertTrue(((q > 0) & (q < 1)).all())
        poe, annual = run('0.2 0.8')
        numpy.testing.assert_allclose(poe, .8 * q, rtol=1e-6)
        numpy.testing.assert_allclose(annual, -numpy.log1p(-.8 * q) / 50,
                                      rtol=1e-6)

    def test_case_10_geometry_branch(self):
        # the same geometry of the characteristic fault A, in the source
        # model or by a characteristicFaultGeometryAbsolute branch, gives the
        # same hazard with Mammarella et al. (2024): the branch is applied
        # (before, it was ignored: +70% and +95% at 1 m) and keeps the
        # declared bottom, dip and top trace
        def line(points):
            return ('<gml:LineString><gml:posList>%s</gml:posList>'
                    '</gml:LineString>' % points)
        simple = ('<simpleFaultGeometry>%s<dip>60.0</dip><upperSeismoDepth>'
                  '0.0</upperSeismoDepth><lowerSeismoDepth>14.0'
                  '</lowerSeismoDepth></simpleFaultGeometry>' %
                  line('10.0 45.0 10.0 45.2158372'))
        complex_ = (
            '<complexFaultGeometry><faultTopEdge>%s</faultTopEdge>'
            '<faultBottomEdge>%s</faultBottomEdge></complexFaultGeometry>' % (
                line('10 45 0 10 45.1 0 10 45.2158372 0'),
                line('10.09 45 12 10.09 45.1 15 10.09 45.2158372 13')))
        fname = os.path.join(os.path.dirname(case_10.__file__),
                             'source_model_char.xml')
        with open(fname, encoding='utf-8') as f:
            text = f.read()
        end = '</simpleFaultGeometry>'
        fault_a = text[text.index('<simpleFaultGeometry>'):
                       text.index(end) + len(end)]
        for geom in (simple, complex_):
            tag = geom[1:geom.index('>')]
            branch = (
                '<logicTreeBranchSet branchSetID="bs_geom" uncertaintyType='
                '"characteristicFaultGeometryAbsolute" applyToSources="A">'
                '<logicTreeBranch branchID="b_g"><uncertaintyModel><surface>'
                '%s</surface></uncertaintyModel><uncertaintyWeight>1.0'
                '</uncertaintyWeight></logicTreeBranch></logicTreeBranchSet>'
                '</logicTree>' % geom.replace(
                    '<%s>' % tag, '<%s spacing="4">' % tag, 1))
            rates = []
            for job in (
                    self.copy_case(case_10, {'source_model_char.xml': [
                        (fault_a, geom)]}),
                    self.copy_case(case_10, {
                        'source_model_logic_tree_char.xml': [
                            ('</logicTree>', branch)]})):
                self.run_calc(
                    job, 'job_char.ini', rupture_mesh_spacing='4',
                    complex_fault_mesh_spacing='4',
                    pfd_logic_tree_file='pfd_logic_tree_mammarella.xml')
                rates.append(self.by_src()[0])
            numpy.testing.assert_allclose(rates[1], rates[0], rtol=1e-6)

    def test_case_10_source_ids_from_the_xml(self):
        # applyToSources is checked against the source elements: the
        # attributes of a source can come in any order, and a source in a
        # comment is not a source (before, A was rejected with its name
        # before its ID, and Ghost was accepted)
        bset = 'branchSetID="bs_psr"'
        dest = self.copy_case(case_10, {
            'source_model.xml': [('id="A" name="Fault A"',
                                  'name="Fault A" id="A"')],
            'pfd_logic_tree.xml': [(bset, bset + ' applyToSources="A"')]})
        self.run_calc(dest, 'job.ini')
        ghost = '<!-- <simpleFaultSource id="Ghost" name="G"> -->'
        dest = self.copy_case(case_10, {
            'source_model.xml': [('</sourceGroup>',
                                  ghost + '</sourceGroup>')],
            'pfd_logic_tree.xml': [(bset, bset + ' applyToSources="Ghost"')]})
        with self.assertRaises(InvalidFile) as ctx:
            self.run_calc(dest, 'job.ini')
        self.assertIn('no such source', str(ctx.exception))

    def run_case_4_styles(self, values, p0):
        # case_4 with a normal rupture (Mw 5) and a reverse one (Mw 6), and
        # a FixedPrimarySR branch set per style, with the given values
        old = ('<logicTreeBranchSet branchSetID="bs_1_primary_surf_rup"'
               ' uncertaintyType="fdhaPrimarySRModel">')
        bsets = ''.join(
            '<logicTreeBranchSet branchSetID="bs_%s" uncertaintyType='
            '"fdhaPrimarySRModel" applyToStyle="%s"><logicTreeBranch '
            'branchID="SR_%s"><uncertaintyModel>[FixedPrimarySR]\n'
            'value = %s</uncertaintyModel><uncertaintyWeight>1.0'
            '</uncertaintyWeight></logicTreeBranch></logicTreeBranchSet>\n'
            % (style, style, style, value) for style, value in values)
        dest = self.copy_case(case_4, {'pfd_logic_tree.xml': [
            (old, bsets + '<logicTreeBranchSet branchSetID="unused" '
             'uncertaintyType="fdhaPrimarySRModel" applyToStyle='
             '"strike-slip">'),
            (' applyToBranches="B1_PRIMARY_SURF_RUP"', '')]})
        with hdf5.File(os.path.join(dest, 'ssm.hdf5'), 'r+') as f:
            f['1/rake'][:] = [-90., 90., 90.]
            f['1/probs_occur'][:] = numpy.c_[p0, 1 - numpy.array(p0)]
        self.run_calc(dest, 'job.ini')
        return self.calc.datastore['mean_rates_by_src'][0, 0, :, 0]

    def test_case_4_style_of_each_rupture(self):
        # the style comes from the rake of each rupture, not from the source
        # (a multi-fault source has none, i.e. strike-slip before). P(SR)
        # multiplies the rate, so with 0.2 for the normal rupture and 0.6
        # for the reverse one the rate is 0.2 lam0 + 0.6 lam1, lam0 and
        # lam1 being the rates of each rupture alone with P(SR) = 1 (the
        # other has P0 = 1)
        both = [('normal', 1.), ('reverse', 1.)]
        lam0 = self.run_case_4_styles(both, [.8, 1., .9])
        lam1 = self.run_case_4_styles(both, [1., .7, .9])
        self.assertGreater(lam1[-1], 10 * lam0[-1])
        mixed = self.run_case_4_styles(
            [('normal', .2), ('reverse', .6)], [.8, .7, .9])
        numpy.testing.assert_allclose(mixed, .2 * lam0 + .6 * lam1,
                                      rtol=1e-5)

    def test_stat_curve_long_investigation_time(self):
        # one level, two realizations: over a long investigation time the
        # probability of the first one rounds to 1, and a rate recomputed
        # from it saturates at 100 instead of 43.76
        rates = numpy.array([[43.76, 0.5]])
        weights = numpy.array([0.01, 0.99])
        [mean] = get_stat_curve(rates, weights, mean_curve)
        self.assertAlmostEqual(mean, -numpy.expm1(-(0.4376 + 0.495)))
        [saturated] = to_probs(mean_curve(to_rates(to_probs(rates)).T,
                                          weights))
        self.assertGreater(saturated - mean, 0.1)

    def test_case_3_weights_in_double_precision(self):
        # the statistics use the weights of the realizations in double
        # precision, as in the classical calculator: their float32 copy in
        # the datastore moves a quantile at the cumulative weight of a
        # realization (0.7 is stored as 0.69999999)
        with mock.patch('openquake.calculators.displacement.get_stat_curve',
                        wraps=get_stat_curve) as stat:
            self.run_calc(case_3.__file__, 'job.ini')
        weights = [rlz.weight[-1]
                   for rlz in self.calc.full_lt.get_realizations()]
        self.assertTrue(stat.call_args_list)
        for call in stat.call_args_list:
            self.assertEqual(call.args[1].dtype, numpy.float64)
            numpy.testing.assert_array_equal(call.args[1], weights)

    def run_case_4(self, probs_occur, **params):
        # case_4 with other probabilities of occurrence of its 3 ruptures
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        dest = os.path.join(tmp, 'case_4')
        shutil.copytree(os.path.dirname(case_4.__file__), dest)
        with hdf5.File(os.path.join(dest, 'ssm.hdf5'), 'r+') as h5:
            del h5['1/probs_occur']
            h5['1/probs_occur'] = numpy.array(probs_occur, float)
        # the source model declares the time of its probabilities, which
        # must be the investigation time of the job
        itime = params.get('investigation_time', '1.0')
        ssm = os.path.join(dest, 'ssm.xml')
        with open(ssm, encoding='utf-8') as f:
            text = f.read()
        with open(ssm, 'w', encoding='utf-8') as f:
            f.write(text.replace('investigation_time="1.0"',
                                 'investigation_time="%s"' % itime))
        self.run_calc(os.path.join(dest, 'job.ini'), 'job.ini', **params)
        dstore = self.calc.datastore
        return (dstore['hcurves-rlzs'][0, 0, 0].astype(float),
                dstore['mean_rates_by_src'][:])

    def test_case_4_one_year(self):
        # Same independent reference as test_case_4, before time scaling.
        self.run_calc(case_4.__file__, 'job.ini')
        ds = self.calc.datastore
        expected = .0116108750233
        numpy.testing.assert_allclose(ds['mean_rates_by_src'][0, 0, -1, 0],
                                      expected, rtol=1e-6)
        numpy.testing.assert_allclose(ds['hcurves-rlzs'][0, 0, 0, -1],
                                      -numpy.expm1(-expected), rtol=1e-6)

    def test_case_4_probabilities_of_occurrence(self):
        # with infer_occur_rates = false (the default) the ruptures carry the
        # distribution of the number of occurrences in the investigation
        # time, used in full as in the classical calculator: P(no
        # exceedance) = sum_k p(k) (1 - q)^k (before, zero hazard)
        p0 = numpy.array([.8, .7, .9])  # P(no occurrence) of the ruptures
        poisson, _ = self.run_case_4(numpy.c_[p0, 1 - p0],
                                     infer_occur_rates='true')
        # the Poisson distribution with the same P(no occurrence) gives the
        # curve obtained by inferring the rates
        k = numpy.arange(40)
        lam = -numpy.log(p0)[:, None]
        pmf = numpy.exp(-lam + k * numpy.log(lam) - numpy.cumsum(
            numpy.log(numpy.maximum(k, 1))))
        got, by_src = self.run_case_4(pmf, infer_occur_rates='false')
        numpy.testing.assert_allclose(got, poisson, rtol=1e-6)
        # exactly one and exactly two occurrences: no P(no occurrence) to
        # infer a rate from, and P(no exceedance) is squared
        one, by_src = self.run_case_4([[0., 1., 0.]] * 3,
                                      infer_occur_rates='false')
        two, _ = self.run_case_4([[0., 0., 1.]] * 3,
                                 infer_occur_rates='false')
        self.assertTrue((one > 0).all())
        self.assertTrue(numpy.isfinite(by_src).all())
        numpy.testing.assert_allclose(two, 1 - (1 - one) ** 2, rtol=1e-6)

    def test_case_4_inferred_rates_investigation_time(self):
        # the probabilities of occurrence refer to the investigation time:
        # the same source over 50 years gives the same annual rates
        p0 = numpy.array([.8, .7, .9])
        curve1, by_src1 = self.run_case_4(numpy.c_[p0, 1 - p0],
                                          infer_occur_rates='true')
        p50 = p0 ** 50
        curve50, by_src50 = self.run_case_4(
            numpy.c_[p50, 1 - p50], infer_occur_rates='true',
            investigation_time='50')
        numpy.testing.assert_allclose(by_src50, by_src1, rtol=1e-6)
        annual = -numpy.log1p(-curve1)
        numpy.testing.assert_allclose(
            curve50, -numpy.expm1(-50 * annual), rtol=1e-5)

    def test_case_4_split_source(self):
        # a multi-fault source with more ruptures than BLOCKSIZE is split in
        # blocks "1:0", "1:1", which the tasks read from the datastore: a
        # branch set with applyToSources="1" applies to them
        bset = 'branchSetID="bs_1_primary_surf_rup"'
        dest = self.copy_case(case_4, {'pfd_logic_tree.xml': [
            (bset, bset + ' applyToSources="1"')]})
        modes = []  # SWMR mode when the outputs are written
        post_execute = DisplacementCalculator.post_execute

        def spy(calc, *args):
            modes.append(calc.datastore.hdf5.swmr_mode)
            return post_execute(calc, *args)
        with mock.patch('openquake.hazardlib.source.multi_fault.BLOCKSIZE', 2):
            self.run_calc(case_4.__file__, 'job.ini')
            ref = self.calc.datastore['hcurves-stats'][0, 0, 0]
            with mock.patch.object(
                    DisplacementCalculator, 'post_execute', spy):
                self.run_calc(os.path.join(dest, 'job.ini'), 'job.ini')
        ids = sorted(src.source_id for grp in self.calc.csm.src_groups
                     for src in grp)
        self.assertEqual(ids, ['1:0', '1:1'])
        # the outputs are written after leaving the SWMR mode of the tasks
        self.assertEqual(modes, [False])
        numpy.testing.assert_allclose(
            self.calc.datastore['hcurves-stats'][0, 0, 0], ref, rtol=1e-6)

    def test_case_10_negative_binomial(self):
        # fault A with a negative binomial TOM (rate 0.3, alpha 2): with q
        # the probability that one event exceeds the level, the probability
        # of no exceedance in the investigation time T is
        # (1 + alpha * rate * T * q) ** (-1 / alpha); where q = 0 (off the
        # trace, primary displacement only) there is no hazard at all
        head = ('<characteristicFaultSource id="A" name="Fault A" '
                'tectonicRegion="Active Shallow Crust">\n'
                '        <incrementalMFD binWidth="0.1" minMag="6.0">\n'
                '          <occurRates>1.0E-3</occurRates>')
        sites = '10.0 45.1079186, 10.025 45.1079186'
        poisson = self.copy_case(case_10, {'source_model_char.xml': [
            (head, head.replace('1.0E-3', '0.3'))]})
        negbinom = self.copy_case(case_10, {'source_model_char.xml': [
            (head, head.replace('1.0E-3', '0.3').replace(
                'tectonicRegion="Active Shallow Crust">',
                'tectonicRegion="Active Shallow Crust" '
                'tom="NegativeBinomialTOM" mu="0.3" alpha="2">', 1))]})

        def run(path, **params):
            self.run_calc(os.path.join(path, 'job_char.ini'), 'job_char.ini',
                          sites=sites, **params)
            on = numpy.argmin(numpy.abs(self.calc.sitecol.lons - 10.0))
            curves = self.calc.datastore['hcurves-stats'][:, 0, 0]
            return curves[on].astype(float), curves[1 - on]
        poe, _ = run(poisson)
        q = -numpy.log1p(-poe) / 0.3  # exceedance probability of one event
        self.assertTrue((q > 0).all())
        for itime in (1, 50):
            got, off = run(negbinom, investigation_time=str(itime))
            expected = 1 - (1 + 2 * 0.3 * itime * q) ** -.5
            # the closed form is the series summed by the TOM itself
            tom = NegativeBinomialTOM(itime, mu=0.3, alpha=2.)
            numpy.testing.assert_allclose(
                1 - tom.get_probability_no_exceedance(0.3, q[None])[0],
                expected, rtol=1e-9)
            numpy.testing.assert_allclose(got, expected, rtol=1e-5)
            numpy.testing.assert_array_equal(off, 0.)

    def test_case_4_nonfinite_probabilities(self):
        # A NaN can pass the HDF5 PMF sum check and hide valid ruptures.
        probs = [[numpy.nan, .2], [.7, .3], [.9, .1]]
        with self.assertRaisesRegex(InvalidFile, 'Non-finite occurrence'):
            self.run_case_4(probs, infer_occur_rates='false')

    def test_case_4_single_precision_probabilities(self):
        # the probabilities of occurrence stored in single precision do not
        # sum to 1 exactly (0.9 + 0.1 = 0.99999998): they are normalized,
        # and off the trace (primary displacement only, q = 0) the hazard
        # is exactly 0
        sites = '10.25 45.0, 10.25 45.015'
        curves = {}
        for dtype in ('float64', 'float32'):
            dest = self.copy_case(case_4, {})
            lt = os.path.join(dest, 'pfd_logic_tree.xml')
            with open(lt, encoding='utf-8') as f:
                text = f.read()
            primary = text[:text.index(
                '<logicTreeBranchSet branchSetID="bs_3_secondary_surf_rup"')]
            with open(lt, 'w', encoding='utf-8') as f:
                f.write(primary + '</logicTree>\n</nrml>\n')
            with hdf5.File(os.path.join(dest, 'ssm.hdf5'), 'r+') as h5:
                del h5['1/probs_occur']
                h5['1/probs_occur'] = numpy.array(
                    [[.9, .1], [.7, .3], [.9, .1]], dtype)
            self.run_calc(os.path.join(dest, 'job.ini'), 'job.ini',
                          sites=sites, infer_occur_rates='false')
            on = numpy.argmin(numpy.abs(self.calc.sitecol.lats - 45.0))
            hcurves = self.calc.datastore['hcurves-stats'][:, 0, 0]
            curves[dtype] = hcurves[on], hcurves[1 - on]
        for dtype, (on_trace, off_trace) in curves.items():
            self.assertTrue((on_trace > 0).all())
            numpy.testing.assert_array_equal(off_trace, 0.)
        numpy.testing.assert_allclose(
            curves['float32'][0], curves['float64'][0], rtol=1e-6)

    def test_case_10_mutex_sources(self):
        # the calculator does not use the weights of mutually exclusive
        # sources: such a group is rejected
        group = ('<sourceGroup name="faults" '
                 'tectonicRegion="Active Shallow Crust">')
        dest = self.copy_case(case_10, {'source_model_char.xml': [
            ('id="A"', 'id="fault:0"'), ('id="B"', 'id="fault:1"'),
            (group, group.replace(
                '>', ' src_interdep="mutex" srcs_weights="0.25 0.75">'))]})
        with self.assertRaises(InvalidFile) as ctx:
            self.run_calc(os.path.join(dest, 'job_char.ini'), 'job_char.ini')
        self.assertIn('mutually exclusive', str(ctx.exception))

    def test_case_10_mutex_ruptures(self):
        # as for the sources: the calculator does not use the weights of
        # mutually exclusive ruptures, so the group is rejected
        dest = self.copy_case(case_10, {'source_model_explicit.xml': [
            ('<sourceGroup ', '<sourceGroup rup_interdep="mutex" '),
            ('id="C"', 'id="C" rup_weights="0.33 0.67"')]})
        with self.assertRaisesRegex(InvalidFile, 'rup_interdep="mutex"'):
            self.run_calc(dest, 'job_kite.ini', source_model_logic_tree_file=(
                'source_model_logic_tree_explicit.xml'))

    def test_case_10_cluster_sources(self):
        # the calculator does not use the occurrence rate of a cluster of
        # sources: such a group is rejected
        group = ('<sourceGroup name="faults" '
                 'tectonicRegion="Active Shallow Crust">')
        dest = self.copy_case(case_10, {'source_model_char.xml': [
            (group, group.replace('>', ' cluster="true" tom="PoissonTOM" '
                                  'occurrence_rate="0.1">'))]})
        with self.assertRaises(InvalidFile) as ctx:
            self.run_calc(os.path.join(dest, 'job_char.ini'), 'job_char.ini')
        self.assertIn('cluster', str(ctx.exception))

    def test_case_4_inferred_rate_from_zero_probability(self):
        # infer_occur_rates = true needs P(no occurrence) > 0
        # MultiFaultSource already rejects this during conversion.
        with self.assertRaisesRegex(AssertionError, 'P0=0 for rupture 0'):
            self.run_case_4([[0., 1.], [.7, .3], [.9, .1]],
                            infer_occur_rates='true')


def test_single_event():
    # A 50-year Bernoulli forecast p=0.8, conditional exceedance q=0.5.
    rate = explicit_rates([.2, .8], numpy.array([[.5]]))
    numpy.testing.assert_allclose(-numpy.expm1(-rate), [[.4]], rtol=1e-14)
    numpy.testing.assert_allclose(rate / 50, [[-numpy.log(.6) / 50]])


def test_explicit_rates():
    # exactly 20 occurrences: -log P(no exceedance) = -20 log(1 - q) in both
    # tails (P(no exceedance) = 1e-20 at q = 0.9, where the probability of
    # exceedance rounds to 1); at q = 1, the rate at the largest q below 1,
    # 20 * 53 log 2, which is larger than -log 1e-45
    probs = numpy.zeros(21)
    probs[20] = 1.
    q = numpy.array([[0., 1e-12, .9, .99, 1.]])
    expected = [0., -20 * numpy.log1p(-1e-12), -20 * numpy.log(.1),
                -20 * numpy.log(.01), 20 * 53 * numpy.log(2.)]
    numpy.testing.assert_allclose(explicit_rates(probs, q)[0], expected,
                                  rtol=1e-12)
    # no floor on a positive probability of no exceedance: 40 occurrences
    # at q = 0.99 give 1e-80, i.e. a rate of 184.2
    probs = numpy.zeros(41)
    probs[40] = 1.
    numpy.testing.assert_allclose(
        explicit_rates(probs, numpy.array([[.99]])), [[-40 * numpy.log(.01)]],
        rtol=1e-12)
    # P(no exceedance) below the smallest double, subnormal probabilities
    # and subnormal q: the expected underflows do not raise in strict mode
    probs = numpy.zeros(1001)
    probs[1000] = 1.
    poisson = stats.poisson.pmf(numpy.arange(60), 1e-6)
    dense = stats.poisson.pmf(numpy.arange(1200), 10.)  # subnormal entries
    with numpy.errstate(all='raise'):
        many = explicit_rates(probs, numpy.array([[.9]]))
        tiny = explicit_rates(poisson, numpy.array([[1e-300]]))
        mean = explicit_rates(dense, numpy.array([[.1]]))
        subq = explicit_rates([0., 1.], numpy.array([[1e-310]]))
    numpy.testing.assert_allclose(many, [[-1000 * numpy.log(.1)]], rtol=1e-12)
    numpy.testing.assert_allclose(tiny, [[1e-306]], rtol=1e-12)
    numpy.testing.assert_allclose(mean, [[1.]], rtol=1e-12)  # 10 * 0.1
    numpy.testing.assert_allclose(subq, [[1e-310]], rtol=1e-12)
    # q = 1 with a positive probability of no occurrence
    numpy.testing.assert_allclose(
        explicit_rates([.3, .7], numpy.ones((1, 1))), [[-numpy.log(.3)]],
        rtol=1e-12)
    # probabilities stored in single precision: exactly 0 where q = 0
    probs32 = numpy.array([.9, .1], numpy.float32)
    assert explicit_rates(probs32, numpy.zeros((1, 3))).tolist() == [[0.] * 3]
    # At nonzero q the small float32 normalization error is observable.
    p0, p1 = probs32.astype(float)
    numpy.testing.assert_allclose(
        explicit_rates(probs32, numpy.array([[.5]])),
        [[-numpy.log1p(-.5 * p1 / (p0 + p1))]], rtol=1e-12)


def test_explicit_rates_certainty():
    # at q = 1 only p(0) is left: the rate is -log max(p(0), 1e-45) (69.1
    # for p(0) = 1e-30), and it does not decrease as the occurrence becomes
    # more likely
    p0s = [.5, 1e-17, 1e-30, 1e-46, 0.]
    rates = [explicit_rates([p0, 1. - p0], numpy.ones((1, 1)))[0, 0]
             for p0 in p0s]
    numpy.testing.assert_allclose(
        rates, -numpy.log(numpy.maximum(p0s, 1e-45)), rtol=1e-12)
    # in single precision p(0) = 1e-46 is 0: the same rate
    probs32 = numpy.array([1e-46, 1.], numpy.float32)
    assert explicit_rates(probs32, numpy.ones((1, 1)))[0, 0] == rates[-1]
    # and it grows with q: the largest double below 1, then 1
    q = numpy.array([[numpy.nextafter(1., 0.), 1.]])
    numpy.testing.assert_allclose(
        explicit_rates([0., 1.], q), [[53 * numpy.log(2.), rates[-1]]],
        rtol=1e-12)
    # three or more certain occurrences: at q = 1, the rate at the largest q
    # below 1 (53 log 2 per occurrence), since -log 1e-45 is lower, so that
    # the rate never decreases as q grows (40 occurrences: 184.2 at 0.99)
    probs = numpy.zeros(41)
    probs[40] = 1.
    q = numpy.array([[.99, numpy.nextafter(1., 0.), 1.]])
    numpy.testing.assert_allclose(
        explicit_rates(probs, q), [[-40 * numpy.log(.01),
                                    40 * 53 * numpy.log(2.),
                                    40 * 53 * numpy.log(2.)]], rtol=1e-12)
    # exactly 2 occurrences, with the model of Petersen et al. (2011) at
    # 0.1 mm (q = 1 where P(SR) = 1) and weights 0.99 and 0.01 on P(SR) = 0.2
    # and 1: -log 1e-45 at q = 1, so the mean is 0.7719 (the 0.7119 of the
    # model needs 1 - q from the model)
    rates = [explicit_rates([0., 0., 1.], numpy.array([[q]]))[0, 0]
             for q in (.2, 1.)]
    numpy.testing.assert_allclose(
        rates, [-2 * numpy.log(.8), -numpy.log(1e-45)], rtol=1e-12)
    numpy.testing.assert_allclose(
        get_stat_curve(numpy.array([rates]), numpy.array([.99, .01]),
                       mean_curve), [.77190369], rtol=1e-7)
    # the model of Petersen et al. (2011) gives q = 1 at 0.1 mm for M 7.5 at
    # x/L = 0.517, where 1 - q is 3.7e-18: with weights 0.99 and 0.01 on
    # P(SR) = 0.2 and 1 the mean is finite (0.7155, as before; the exact
    # 0.463 needs 1 - q from the model), and so is the std (an infinite rate
    # gave a mean of 1 and a NaN std)
    rates = numpy.array([[-numpy.log(.8), -numpy.log(1e-45)]])  # (L, R)
    weights = numpy.array([.99, .01])
    numpy.testing.assert_allclose(
        get_stat_curve(rates, weights, mean_curve), [.71551514], rtol=1e-7)
    assert numpy.isfinite(get_stat_curve(rates, weights, std_curve)).all()
    # a quantile at the cumulative weight of a realization, next to a large
    # rate (1000 occurrences at q = 0.99): 0.2 with the weights in double
    # precision, 0.20015 with their float32 copy in the datastore
    rates = numpy.array([[-numpy.log(.8), -1000 * numpy.log(.01)]])
    numpy.testing.assert_allclose(
        get_stat_curve(rates, numpy.array([.7, .3]),
                       functools.partial(quantile_curve, .7)), [.2],
        rtol=1e-12)
