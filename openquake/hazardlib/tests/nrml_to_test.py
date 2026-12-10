# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2021, GEM Foundation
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
import ast
import csv
import pathlib
import shutil
import unittest
import tempfile
from openquake.hazardlib.nrml_to import convert_to
from openquake.hazardlib import nrml
from openquake.hazardlib.geo.packager import GeoPackager

CD = pathlib.Path(__file__).parent


def read_rows(fname):
    """
    :returns: the rows of a CSV file, with the dictionaries in the mfd and
              geomprops columns parsed, so that the comparison does not
              depend on their key order
    """
    with open(fname) as f:
        rows = list(csv.DictReader(f))
    for row in rows:
        for col in ['mfd', 'geomprops']:
            row[col] = ast.literal_eval(row[col])
    return rows


class TestCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()

    def test_multi_fault(self):
        gmodel = CD / 'data/sections/sections_mix.xml'
        smodel = CD / 'data/sections/sources.xml'
        convert_to('csv', [smodel], geometry=gmodel, outdir=self.tmpdir)
        try:
            convert_to('gpkg', [smodel], geometry=gmodel, outdir=self.tmpdir)
        except ImportError as exc:  # missing fiona
            raise unittest.SkipTest(str(exc))

    def test_gridded_and_kite(self):
        # the planar, gridded and kite sources are exported, each one in
        # its own layer: X6 (multipolygon), X4 (multipoint), X5 (multiline)
        smodel = CD / 'data/sections/sources_gridded.xml'
        convert_to('csv', [smodel], outdir=self.tmpdir)
        tmp = pathlib.Path(self.tmpdir)
        rows = (tmp / 'sources_gridded_X6.csv').read_text().splitlines()
        self.assertEqual(len(rows), 2)  # header and one source
        self.assertTrue(rows[1].startswith('001,Planar source,'))
        rows = (tmp / 'sources_gridded_X4.csv').read_text().splitlines()
        self.assertEqual(len(rows), 2)  # header and one source
        self.assertTrue(rows[1].startswith('002,Gridded source,'))
        self.assertIn('MULTIPOINT Z(-65.00000 -0.10000 50.00000', rows[1])
        rows = (tmp / 'sources_gridded_X5.csv').read_text().splitlines()
        self.assertEqual(len(rows), 2)  # header and one source
        self.assertTrue(rows[1].startswith('003,Kite source,'))
        self.assertIn('MULTILINESTRING Z((-65.00000 -0.10000 50.00000, '
                      '-65.00000 0.10000 50.00000), ', rows[1])
        try:
            convert_to('gpkg', [smodel], outdir=self.tmpdir)
        except ImportError as exc:  # missing fiona
            raise unittest.SkipTest(str(exc))

    def test_roundtrip(self):
        # gpkg -> nrml -> csv gives the same characteristic sources, for
        # simple and complex faults, planar, gridded and kite surfaces
        tmp = pathlib.Path(self.tmpdir)
        for fixture in ['sections/sources_gridded.xml',
                        'sections/characteristic.xml']:
            smodel = CD / 'data' / fixture
            name = smodel.stem
            try:
                convert_to('gpkg', [smodel], outdir=self.tmpdir)
            except ImportError as exc:  # missing fiona
                raise unittest.SkipTest(str(exc))
            rt = tmp / ('rt_' + name)
            rt.mkdir()
            GeoPackager(str(tmp / (name + '.gpkg'))).to_nrml(
                str(rt / (name + '.xml')))
            for outdir, model in [('csv1', smodel),
                                  ('csv2', rt / (name + '.xml'))]:
                (tmp / outdir).mkdir(exist_ok=True)
                convert_to('csv', [model], outdir=str(tmp / outdir))
            for csvname in sorted(os.listdir(tmp / 'csv1')):
                if '_X' in csvname and csvname.startswith(name):
                    self.assertEqual(read_rows(tmp / 'csv2' / csvname),
                                     read_rows(tmp / 'csv1' / csvname))

    def test_mutex_roundtrip(self):
        # Sources in different geometry layers must keep their weights.
        tmp = pathlib.Path(self.tmpdir)
        fixture = CD / 'data/sections/characteristic.xml'
        source = tmp / 'mutex.xml'
        source.write_text(fixture.read_text().replace(
            'name="group1"', 'name="group1" src_interdep="mutex" '
            'srcs_weights="0.1 0.2 0.3 0.4"'))
        try:
            convert_to('gpkg', [source], outdir=self.tmpdir)
        except ImportError as exc:
            raise unittest.SkipTest(str(exc))
        output = tmp / 'restored.xml'
        GeoPackager(str(tmp / 'mutex.gpkg')).to_nrml(str(output))
        original = nrml.read(source).sourceModel[0]
        restored = nrml.read(output).sourceModel[0]
        self.assertEqual(
            list(zip([node['id'] for node in restored],
                     restored['srcs_weights'])),
            list(zip([node['id'] for node in original],
                     original['srcs_weights'])))

    def test_unsupported_raises(self):
        # a surface which cannot be converted is an error, not a skip
        text = (CD / 'data/sections/sources_gridded.xml').read_text()
        fname = pathlib.Path(self.tmpdir) / 'foo.xml'
        fname.write_text(text.replace('griddedSurface', 'fooSurface'))
        with self.assertRaises(NotImplementedError) as ctx:
            convert_to('csv', [fname], outdir=self.tmpdir)
        self.assertIn('fooSurface', str(ctx.exception))

    def tearDown(self):
        shutil.rmtree(self.tmpdir)
