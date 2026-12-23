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

import os
import shutil
import tempfile
from unittest import mock

import numpy

from openquake.baselib import hdf5
from openquake.hazardlib import InvalidFile
from openquake.commonlib import readinput
from openquake.calculators.export import export
from openquake.calculators.getters import MapGetter
from openquake.calculators.tests import CalculatorTestCase
from openquake.calculators.displacement import _surface_ctxs
from openquake.hazardlib import nrml
from openquake.hazardlib.sourceconverter import SourceConverter
from openquake.hazardlib.sourcewriter import write_source_model
from openquake.pfd.primary_surf_rup.mammarella2024 import (
    Mammarella2024PrimarySR)
from openquake.qa_tests_data.pfd import case_1, case_2, case_3, case_4
from openquake.qa_tests_data.pfd import case_5, case_6, case_7, case_8
from openquake.qa_tests_data.pfd import case_10

MAMMARELLA = dict(MSR=0, HDD_str='AGG_N', style='normal', dip_sigma=5.,
                  t_d=2., Zs_sigma=2., t_z=2.)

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
        # 3 ruptures, but only the 2 surface-reaching ones are used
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
        # reference: the annual rates of the 2 ruptures within
        # maximum_distance (the third reaches the surface too, but is 19.66
        # km away), from the model equations integrated with mpmath
        annual = numpy.array([0.182622518715, 0.182252871092,
                              0.175129447371, 0.111614969651,
                              0.0116108750233])
        numpy.testing.assert_allclose(
            dstore['mean_rates_by_src'][0, 0, :, 0], annual, rtol=1e-6)
        # 0.440406 at 1 m (before #12260, 1.0)
        numpy.testing.assert_allclose(
            dstore['hcurves-rlzs'][0, 0, 0], -numpy.expm1(-50 * annual),
            rtol=1e-6)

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
        # them: in an independent and in a mutex group (whose numbers of
        # ruptures are stored while the sources are read) and with source
        # sampling (which splits the sources by magnitude)
        sm = 'source_model.xml'
        mutex = [('name="faults"', 'name="faults" src_interdep="mutex" '
                  'srcs_weights="0.5 0.5"'),
                 ('id="A"', 'id="F:01"'), ('id="B"', 'id="F:02"')]
        mags = [('1.0E-3</occurRates>', '1.0E-3 5.0E-4</occurRates>')]
        checks = {'plain': ([], None, 'A'), 'mutex': (mutex, None, 'F:01'),
                  'sampled': (mags, {'OQ_SAMPLE_SOURCES': '0.5'}, 'A')}
        refs = {name: self.check_depths(
            {sm: (sm, edits + [LOWER])}, {sm: (sm, edits + [LOWER, DIST])},
            env, src_id) for name, (edits, env, src_id) in checks.items()}
        # mutex: A and B
        self.assertEqual(list(refs['mutex'][2]), [5, 12])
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
            # probability of occurrence. Only the contexts are checked: the
            # annual rates of non-parametric sources are not defined yet
            self.run_calc(self.explicit_copy(), 'job_kite.ini',
                          rupture_mesh_spacing=mesh,
                          source_model_logic_tree_file=(
                              'source_model_logic_tree_explicit.xml'))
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
