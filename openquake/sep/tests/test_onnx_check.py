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
# OpenQuake is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with OpenQuake.  If not, see <http://www.gnu.org/licenses/>.

import os
import unittest
from unittest import mock

from openquake import qa_tests_data
from openquake.baselib import onnx
from openquake.commonlib import readinput
from openquake.hazardlib import valid

# scenario job using the TodorovicSilva2022NonParametric secondary peril
JOB_INI = os.path.join(os.path.dirname(qa_tests_data.__file__),
                       'scenario', 'case_27', 'job.ini')


class OnnxCheckTestCase(unittest.TestCase):

    def test_check_onnxruntime_missing(self):
        with mock.patch.object(onnx, 'onnxruntime', None):
            with self.assertRaises(ImportError) as ctx:
                onnx.check_onnxruntime('Some model')
        self.assertIn('Some model requires onnxruntime', str(ctx.exception))

    def test_gsim_error_names_the_gsim(self):
        with mock.patch.object(onnx, 'onnxruntime', None):
            with self.assertRaises(ImportError) as ctx:
                valid.gsim('Karimzadeh2023Azores')
        self.assertIn('Karimzadeh2023Azores requires onnxruntime',
                      str(ctx.exception))

    def test_validation_fails_before_the_calculation(self):
        # the missing dependency must be reported by the validation of
        # the job, not later by the secondary peril prepare
        with mock.patch.object(onnx, 'onnxruntime', None):
            with self.assertRaises(ImportError) as ctx:
                readinput.get_oqparam(JOB_INI)
        self.assertIn('TodorovicSilva2022NonParametric', str(ctx.exception))

    @unittest.skipIf(onnx.onnxruntime is None, 'onnxruntime not installed')
    def test_validation_ok_with_onnxruntime(self):
        oq = readinput.get_oqparam(JOB_INI)
        self.assertEqual(oq.secondary_perils,
                         ['TodorovicSilva2022NonParametric'])
