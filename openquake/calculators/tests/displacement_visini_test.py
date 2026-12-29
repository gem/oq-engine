# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2024-2026 Yen-Shin Chen (OGS), GEM Foundation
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
"""
Tests of the combined distributed pipeline of Visini et al. (2025) in the
displacement calculator, on the example of Figure 13 of the paper.
"""
import types
from unittest import mock

import numpy

from openquake.hazardlib.calc.displacement import DEFAULT_RED_CFG
from openquake.hazardlib.pfd_lt import PfdModelChoice
from openquake.pfd.secondary_surf_rup.visini2025 import Visini2025SecondarySR
from openquake.calculators.displacement import get_adapters
from openquake.calculators.tests import CalculatorTestCase
from openquake.qa_tests_data.pfd import case_12

# Figure 13, case 3 (Combination A only), digitised
FIG13_CASE3 = numpy.array([
    (0.011030787448822162, 0.012915496650148853),
    (0.015057949738203524, 0.012451970847350332),
    (0.03280444456901419, 0.01200508057748408),
    (0.054108030447979176, 0.01037225095407058),
    (0.08040794477273697, 0.0086398844948397),
    (0.10774631717059376, 0.007464760408417128),
    (0.1518260253176695, 0.00557226479550718),
    (0.32188283368461307, 0.002234633726916597),
    (0.5267754081900561, 0.0009641108804907511),
    (0.7515188004346643, 0.00046415888336127865),
    (1.052442440549952, 0.0002002568136043121),
    (2.217505275253934, 0.000010000000000000021)])


def versus_published(imls, rates, published):
    """
    :returns: the ratios of the rates to the published curve, interpolated
        in log-log at the levels inside its range and below the +3 sigma
        truncation (d <= 2 m)
    """
    x, y = published.T
    ok = (imls >= x[0]) & (imls <= min(2.0, x[-1]))
    ref = numpy.exp(numpy.interp(numpy.log(imls[ok]), numpy.log(x),
                                 numpy.log(y)))
    return rates[ok] / ref


class VisiniTestCase(CalculatorTestCase):

    def test_case_12(self):
        # Figure 13, case 3: Combination A alone, conditional on surface
        # rupture, 2 km from the trace; the branch asks for the "legacy"
        # segment lengths and the "uniform" placement of the along-strike
        # Monte Carlo
        self.run_calc(case_12.__file__, 'job.ini')
        dstore = self.calc.datastore
        rates = -numpy.log1p(-dstore['hcurves-rlzs'][0, 0, 0, :])
        # P_slice * P_along * P(Y > d) from the two model classes with the
        # settings of the branch, at the context of the engine, not through
        # the calculator. A regression of the calculator path: the models,
        # the distances and the shape reduction are those of the engine, and
        # tpfm is given; rtor and rx are effectively equal at this site. The
        # values pin one seeded Monte Carlo realization, for this NumPy
        expected = numpy.array([
            1.2358316413e-02, 1.2358316413e-02, 1.2358316413e-02,
            1.2269230653e-02, 1.2086547327e-02, 1.1207887880e-02,
            9.8141106545e-03, 8.2108636124e-03, 6.8846333133e-03,
            4.9484696836e-03, 2.1779855168e-03, 9.4059896447e-04,
            4.1066777783e-04, 2.0538707843e-04, 0., 0., 0., 0.])
        numpy.testing.assert_allclose(rates, expected, rtol=1e-5, atol=0)

        # the published curve, from 0.015 to 1 m: 0.88 to 0.97 times it,
        # median 0.90 (1.34 to 1.48, median 1.37, with the old settings)
        imls = numpy.array(self.calc.oqparam.imtls['Disp'])
        ratio = versus_published(imls, rates, FIG13_CASE3)
        self.assertGreaterEqual(len(ratio), 6)
        self.assertTrue(((ratio > .6) & (ratio < 1.5)).all(), ratio)
        self.assertTrue(.8 < numpy.median(ratio) < 1.25, ratio)

    def test_sampling_from_branch(self):
        # the Monte Carlo settings of a Visini2025SecondarySR branch reach
        # the along-strike Monte Carlo, with the widths of the cell (here
        # not square) and the distances of the context (rtor and rx
        # differ); without them, the defaults of the pipeline
        ctx = types.SimpleNamespace(
            rtor=numpy.array([.5]), rx=numpy.array([-.3]),
            length=numpy.array([40.]), x_l=numpy.array([.5]),
            dip=numpy.array([60.]), mag=numpy.array([7.]),
            rake=numpy.array([-90.]))
        fd = PfdModelChoice('Visini2025SecondaryFD', {'case': 'case3'},
                            'b2', 1.)
        for params, expected in [
                ({'pixel_size': 100, 'along_strike_width': 200,
                  'segment_sampling': 'legacy',
                  'distribution_type': 'average'},
                 (100, 200., 'legacy', 'average')),
                ({'pixel_size': 50}, (50, 50., 'truncated', 'uniform'))]:
            sel = {'secondary_surf_displ': fd,
                   'secondary_surf_rup': PfdModelChoice(
                       'Visini2025SecondarySR', params, 'b1', 1.)}
            calc = get_adapters(sel, 0., .2)[0]['secondary_combined']
            sr = calc.sr_model
            with mock.patch.object(
                    sr, 'calculate_rank2_total_probability_vectorized',
                    wraps=sr.calculate_rank2_total_probability_vectorized
                    ) as mc:
                calc.compute(ctx, numpy.array([.1]), DEFAULT_RED_CFG)
            mc.assert_called_once()  # case 3: Combination A only
            kw = mc.call_args.kwargs
            self.assertEqual(
                (kw['across_strike_width'], kw['along_strike_width'],
                 kw['segment_sampling'], kw['distribution_type']), expected)
            numpy.testing.assert_array_equal(kw['r_array'], [500.])
            numpy.testing.assert_array_equal(kw['rx_array'], [-300.])
        # an empty setting is an error, not a default
        with self.assertRaisesRegex(ValueError, 'segment_sampling'):
            Visini2025SecondarySR(segment_sampling='')

    def test_along_strike_width_validated(self):
        # the width reaches the Monte Carlo: true (1 m), infinity and NaN
        # are rejected, a number of meters is kept
        for bad in (True, numpy.bool_(True), float('inf'), float('nan')):
            with self.assertRaisesRegex(ValueError, 'along_strike_width'):
                Visini2025SecondarySR(along_strike_width=bad)
        for good, kept in [(None, None), (1, 1.), (137.5, 137.5)]:
            model = Visini2025SecondarySR(along_strike_width=good)
            self.assertEqual(model.along_strike_width, kept)

    def test_visini_fd_with_another_sr(self):
        # a Visini FD model selects the combined pipeline also with another
        # SR model, which has no Monte Carlo settings: the defaults
        sel = {'secondary_surf_rup': PfdModelChoice(
                   'FixedSecondarySR', {}, 'b1', 1.),
               'secondary_surf_displ': PfdModelChoice(
                   'Visini2025SecondaryFD', {'case': 'case3'}, 'b2', 1.)}
        calc = get_adapters(sel, 0., .2)[0]['secondary_combined']
        self.assertEqual(
            (calc.segment_sampling, calc.distribution_type,
             calc.along_strike_width), ('truncated', 'uniform', 100.))
