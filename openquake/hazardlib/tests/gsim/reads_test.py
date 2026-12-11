# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2026, GEM Foundation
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
import tempfile
import unittest
from openquake.hazardlib.tests.gsim import utils


class ReadsInComputeTestCase(unittest.TestCase):
    # the GSIMs of the registry are checked by the utils module, here
    # only the check itself is tested, on classes outside the registry

    def test_reading_in_compute_is_forbidden(self):
        with tempfile.TemporaryDirectory() as tmp:
            fname = os.path.join(tmp, 'data.txt')
            with open(fname, 'w') as f:
                f.write('1 2 3\n')

            class Reader:
                def compute(self, ctx, imts, mean, sig, tau, phi):
                    with open(fname) as f:
                        f.read()

            utils._forbid_reads(Reader)
            with self.assertRaises(AssertionError) as ctx:
                Reader().compute(None, [], None, None, None, None)
            self.assertIn('data.txt', str(ctx.exception))

    def test_compute_without_reads_is_fine(self):
        class Calculator:
            def compute(self, ctx, imts, mean, sig, tau, phi):
                return 'done'

        utils._forbid_reads(Calculator)
        self.assertEqual(
            Calculator().compute(None, [], None, None, None, None), 'done')
