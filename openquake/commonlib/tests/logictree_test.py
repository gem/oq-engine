# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2010-2026 GEM Foundation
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
import pprint
import codecs
import unittest
import collections
from tempfile import TemporaryDirectory
from xml.parsers.expat import ExpatError
from copy import deepcopy
from urllib.parse import quote_plus
import h5py
import numpy
import pandas

from openquake.baselib import parallel, hdf5, config
from openquake.baselib.general import gettemp
import openquake.hazardlib
from openquake.hazardlib import geo, lt, gsim_lt, logictree, valid, nrml
from openquake.commonlib import readinput, tests
from openquake.hazardlib.source_reader import get_csm
from openquake.qa_tests_data.logictree import case_01, case_12
from openquake.qa_tests_data.classical import case_05
from openquake.hazardlib.tom import PoissonTOM
from openquake.hazardlib.pmf import PMF
from openquake.hazardlib.mfd import TruncatedGRMFD, EvenlyDiscretizedMFD
from openquake.hazardlib.mfd import AlternativeCharacteristicMFD


DATADIR = os.path.join(os.path.dirname(__file__), 'data')
GMPE_TABLE = os.path.join(
    os.path.dirname(openquake.hazardlib.__file__), 'tests', 'gsim', 'data',
    'gsimtables', 'Wcrust_rjb_med.hdf5')
# a logic tree with a data file in a subdirectory
GMPE_TABLE_LT = '''<?xml version="1.0" encoding="UTF-8"?>
<nrml xmlns="http://openquake.org/xmlns/nrml/0.4">
  <logicTree logicTreeID="lt1">
    <logicTreeBranchingLevel branchingLevelID="bl1">
      <logicTreeBranchSet uncertaintyType="gmpeModel" branchSetID="bs1"
                          applyToTectonicRegionType="Active Shallow Crust">
        <logicTreeBranch branchID="b1">
          <uncertaintyModel>
            [GMPETable]
            gmpe_table = "tables/Wcrust_rjb_med.hdf5"
          </uncertaintyModel>
          <uncertaintyWeight>1.0</uncertaintyWeight>
        </logicTreeBranch>
      </logicTreeBranchSet>
    </logicTreeBranchingLevel>
  </logicTree>
</nrml>
'''


class SmltTestCase(unittest.TestCase):
    def test_400_source_models(self):
        # test that too many branches is not raised
        fname = os.path.join(DATADIR, 'drouet_smtlt.xml')
        with self.assertRaises(
                (lt.LogicTreeError, logictree.InvalidFile)) as ctx:
            logictree.SourceModelLogicTree(fname)
        msg = str(ctx.exception)
        assert ('No such file or directory:' in msg
                or 'too many branches' in msg)

    def test_to_node(self):
        # the branchset IDs and the filters are written, so the logic tree
        # read back has the same realizations; when applyToBranches was
        # lost, the logic tree of logictree/case_12 had 18 rlzs instead of 12
        dname = os.path.dirname(case_12.__file__)
        smlt = logictree.SourceModelLogicTree(os.path.join(dname, 'ssmLT.xml'))
        with TemporaryDirectory() as tmp:
            # the source model files must be next to the written file
            dst = shutil.copytree(dname, os.path.join(tmp, 'case_12'))
            out = os.path.join(dst, 'written.xml')
            with open(out, 'wb') as f:
                nrml.write([smlt.to_node()], f)
            new = logictree.SourceModelLogicTree(out)
        self.assertEqual([bs.id for bs in new.branchsets],
                         [bs.id for bs in smlt.branchsets])
        self.assertEqual(sorted(rlz.lt_path for rlz in new.get_realizations()),
                         sorted(rlz.lt_path for rlz in smlt.get_realizations()))

    def test_branchID_serialization(self):
        # with smlt_branch=b2 the branch b1 becomes an empty branch; the
        # branch b2 was overwritten by it in the dictionary of the branches
        # and was lost in the datastore
        fname = os.path.join(os.path.dirname(case_01.__file__),
                             'source_model_logic_tree.xml')
        smlt = logictree.SourceModelLogicTree(fname, branchID='b2')
        self.assertEqual(smlt.branches['b2'].value, 'source_model_2.xml')
        self.assertEqual(smlt.branches['b1'].value, '')
        array, attrs = smlt.__toh5__()
        new = object.__new__(logictree.SourceModelLogicTree)
        new.__fromh5__(array, attrs)
        self.assertEqual(
            [(br.branch_id, br.value, br.weight) for br in
             new.root_branchset.branches],
            [('b2', 'source_model_2.xml', .6), ('b1', '', .4)])


class CompositeLtTestCase(unittest.TestCase):
    def test(self):
        # logic tree for Canada 2015
        ssmLT = os.path.join(DATADIR, 'ssmLT.xml')
        gmmLT = os.path.join(DATADIR, 'gmmLT.xml')
        smlt = logictree.SourceModelLogicTree(ssmLT, test_mode=True)
        gslt = logictree.GsimLogicTree(gmmLT)
        clt = logictree.compose(smlt, gslt)
        sizes = [len(bset) for bset in clt.branchsets]
        self.assertEqual(sizes, [6, 3, 3, 3, 3, 3, 3, 3])
        num_paths = numpy.prod(sizes)  # 13122
        self.assertEqual(len(clt.get_all_paths()), num_paths)


class _TestableSourceModelLogicTree(logictree.SourceModelLogicTree):
    def __init__(self, filename, files):
        # files is a dictionary name -> text containing also filename
        self.files = files
        f = gettemp(files[filename], suffix='.' + filename)
        super().__init__(f)

    def _get_source_model(self, filename):
        return open(gettemp(self.files[filename]))


def _make_nrml(content):
    return ("""<?xml version="1.0" encoding="UTF-8"?>
    <nrml xmlns:gml="http://www.opengis.net/gml"\
          xmlns="http://openquake.org/xmlns/nrml/0.4">\
        %s
    </nrml>""" % content)


def _point_source_model(src_id):
    # a source model with a single point source, used to test the reduction
    # of a logic tree to a single source
    return _make_nrml("""\
    <sourceModel>
        <pointSource id="%s" name="%s"
                     tectonicRegion="Active Shallow Crust">
            <pointGeometry>
                <gml:Point><gml:pos>0.0 0.0</gml:pos></gml:Point>
                <upperSeismoDepth>0.0</upperSeismoDepth>
                <lowerSeismoDepth>10.0</lowerSeismoDepth>
            </pointGeometry>
            <magScaleRel>WC1994</magScaleRel>
            <ruptAspectRatio>0.5</ruptAspectRatio>
            <truncGutenbergRichterMFD aValue="-3.5" bValue="1.0"
                                      minMag="5.0" maxMag="6.5" />
            <nodalPlaneDist>
                <nodalPlane probability="0.3" strike="0.0"
                            dip="90.0" rake="0.0" />
                <nodalPlane probability="0.7" strike="90.0"
                            dip="45.0" rake="90.0" />
            </nodalPlaneDist>
            <hypoDepthDist>
                <hypoDepth probability="0.5" depth="4.0" />
                <hypoDepth probability="0.5" depth="8.0" />
            </hypoDepthDist>
        </pointSource>
    </sourceModel>
    """ % (src_id, src_id))


def _whatever_sourcemodel():
    return _make_nrml("""\
    <sourceModel>
        <simpleFaultSource id="src01" name="Mount Diablo Thrust"
                           tectonicRegion="Active Shallow Crust">
            <simpleFaultGeometry>
                <gml:LineString srsName="urn:ogc:def:crs:EPSG::4326">
                    <gml:posList>
                        -121.82290 37.73010  0.0
                        -122.03880 37.87710  0.0
                    </gml:posList>
                </gml:LineString>
                <dip>38</dip>
                <upperSeismoDepth>8.0</upperSeismoDepth>
                <lowerSeismoDepth>13.0</lowerSeismoDepth>
            </simpleFaultGeometry>
            <magScaleRel>WC1994</magScaleRel>
            <ruptAspectRatio>1.5</ruptAspectRatio>
            <truncGutenbergRichterMFD aValue="-3.5" bValue="1.0"
                                      minMag="5.0" maxMag="7.0" />
            <rake>90.0</rake>
        </simpleFaultSource>

        <simpleFaultSource id="src02" name="Mount Diablo Thrust"
                           tectonicRegion="Active Shallow Crust">
            <simpleFaultGeometry>
                <gml:LineString srsName="urn:ogc:def:crs:EPSG::4326">
                    <gml:posList>
                        -121.82290 37.73010  0.0
                        -122.03880 37.87710  0.0
                    </gml:posList>
                </gml:LineString>
                <dip>38</dip>
                <upperSeismoDepth>8.0</upperSeismoDepth>
                <lowerSeismoDepth>13.0</lowerSeismoDepth>
            </simpleFaultGeometry>
            <magScaleRel>WC1994</magScaleRel>
            <ruptAspectRatio>1.5</ruptAspectRatio>
            <truncGutenbergRichterMFD aValue="-3.5" bValue="1.0"
                                      minMag="5.0" maxMag="7.0" />
            <rake>90.0</rake>
        </simpleFaultSource>

        <pointSource id="src03" name="point"
                     tectonicRegion="Active Shallow Crust">
            <pointGeometry>
                <gml:Point>
                    <gml:pos>-122.0 38.0</gml:pos>
                </gml:Point>
                <upperSeismoDepth>0.0</upperSeismoDepth>
                <lowerSeismoDepth>10.0</lowerSeismoDepth>
            </pointGeometry>
            <magScaleRel>WC1994</magScaleRel>
            <ruptAspectRatio>0.5</ruptAspectRatio>
            <truncGutenbergRichterMFD aValue="-3.5" bValue="1.0"
                                      minMag="5.0" maxMag="6.5" />
            <nodalPlaneDist>
                <nodalPlane probability="0.3" strike="0.0"
                            dip="90.0" rake="0.0" />
                <nodalPlane probability="0.7" strike="90.0"
                            dip="45.0" rake="90.0" />
            </nodalPlaneDist>
            <hypoDepthDist>
                <hypoDepth probability="0.5" depth="4.0" />
                <hypoDepth probability="0.5" depth="8.0" />
            </hypoDepthDist>
        </pointSource>
    </sourceModel>
    """)


def _whatever_sourcemodel_lt(sourcemodel_filename):
    return _make_nrml("""\
    <logicTree logicTreeID="lt1">
        <logicTreeBranchingLevel branchingLevelID="bl1">
            <logicTreeBranchSet uncertaintyType="sourceModel"
                                branchSetID="bs1">
                <logicTreeBranch branchID="b1">
                    <uncertaintyModel>%s</uncertaintyModel>
                    <uncertaintyWeight>1.0</uncertaintyWeight>
                </logicTreeBranch>
            </logicTreeBranchSet>
        </logicTreeBranchingLevel>
    </logicTree>
    """ % sourcemodel_filename)


class SourceModelLogicTreeBrokenInputTestCase(unittest.TestCase):
    def _assert_logic_tree_error(self, filename, files,
                                 exc_class=logictree.LogicTreeError,
                                 exc_filename=None):
        with self.assertRaises(exc_class) as arc:
            _TestableSourceModelLogicTree(filename, files)
        exc = arc.exception
        if '.' in exc.filename:
            suffix = exc.filename.rsplit('.')[1]
            self.assertEqual(suffix, exc_filename or filename)
        return exc

    def test_logictree_invalid_xml(self):
        self._assert_logic_tree_error(
            'broken_xml', {'broken_xml': "<?xml foo bar baz"}, ExpatError)

    def test_logictree_schema_violation(self):
        source = _make_nrml("""\
            <logicTreeSet>
                <logicTree logicTreeID="lt1"/>
            </logicTreeSet>
        """)
        exc = self._assert_logic_tree_error(
            'screwed_schema', {'screwed_schema': source},
            logictree.LogicTreeError)
        self.assertIn('missing logicTree node', exc.message)

    def test_wrong_uncert_type_on_first_branching_level(self):
        source = _make_nrml("""\
            <logicTree logicTreeID="lt1">
              <logicTreeBranchingLevel branchingLevelID="bl1">
                <logicTreeBranchSet uncertaintyType="bGRRelative"
                                    branchSetID="bs1">
                  <logicTreeBranch branchID="b1">
                    <uncertaintyModel>+100</uncertaintyModel>
                    <uncertaintyWeight>1.0</uncertaintyWeight>
                  </logicTreeBranch>
                </logicTreeBranchSet>
              </logicTreeBranchingLevel>
            </logicTree>
        """)
        exc = self._assert_logic_tree_error(
            'logictree', {'logictree': source}, logictree.LogicTreeError
        )
        self.assertEqual(exc.lineno, 4)
        error = 'first branchset must define an uncertainty ' \
                'of type "sourceModel"'
        self.assertTrue(error in str(exc),
                        "wrong exception message: %s" % exc)

    def test_source_model_uncert_on_wrong_level(self):
        lt = _make_nrml("""\
            <logicTree logicTreeID="lt1">
              <logicTreeBranchingLevel branchingLevelID="bl1">
                <logicTreeBranchSet uncertaintyType="sourceModel"
                                    branchSetID="bs1">
                  <logicTreeBranch branchID="b1">
                    <uncertaintyModel>sm1</uncertaintyModel>
                    <uncertaintyWeight>1.0</uncertaintyWeight>
                  </logicTreeBranch>
                </logicTreeBranchSet>
              </logicTreeBranchingLevel>
              <logicTreeBranchingLevel branchingLevelID="bl1">
                <logicTreeBranchSet uncertaintyType="sourceModel"
                                    branchSetID="bs2">
                  <logicTreeBranch branchID="b2">
                    <uncertaintyModel>sm2</uncertaintyModel>
                    <uncertaintyWeight>1.0</uncertaintyWeight>
                  </logicTreeBranch>
                </logicTreeBranchSet>
              </logicTreeBranchingLevel>
            </logicTree>
        """)
        sm = _whatever_sourcemodel()
        exc = self._assert_logic_tree_error(
            'lt', {'lt': lt, 'sm1': sm, 'sm2': sm}, logictree.LogicTreeError
        )
        self.assertEqual(exc.lineno, 13)
        error = 'uncertainty of type "sourceModel" can be defined ' \
                'on first branchset only'
        self.assertEqual(exc.message, error,
                         "wrong exception message: %s" % exc.message)

    def test_branch_id_not_unique(self):
        lt = _make_nrml("""\
            <logicTree logicTreeID="lt1">
              <logicTreeBranchingLevel branchingLevelID="bl1">
                <logicTreeBranchSet uncertaintyType="sourceModel"
                                    branchSetID="bs1">
                  <logicTreeBranch branchID="b1">
                    <uncertaintyModel>sm1</uncertaintyModel>
                    <uncertaintyWeight>0.7</uncertaintyWeight>
                  </logicTreeBranch>
                  <logicTreeBranch branchID="b1">
                    <uncertaintyModel>sm2</uncertaintyModel>
                    <uncertaintyWeight>0.4</uncertaintyWeight>
                  </logicTreeBranch>
                </logicTreeBranchSet>
              </logicTreeBranchingLevel>
            </logicTree>
        """)
        sm = _whatever_sourcemodel()
        exc = self._assert_logic_tree_error(
            'lt', {'lt': lt, 'sm1': sm, 'sm2': sm}, logictree.LogicTreeError
        )
        self.assertEqual(exc.lineno, 10)
        self.assertEqual(exc.message, "branchID 'b1' is not unique",
                         "wrong exception message: %s" % exc.message)

    def test_branches_weight_wrong_sum(self):
        lt = _make_nrml("""\
            <logicTree logicTreeID="lt1">
              <logicTreeBranchingLevel branchingLevelID="bl1">
                <logicTreeBranchSet uncertaintyType="sourceModel"
                                    branchSetID="bs1">
                  <logicTreeBranch branchID="b1">
                    <uncertaintyModel>sm1</uncertaintyModel>
                    <uncertaintyWeight>0.7</uncertaintyWeight>
                  </logicTreeBranch>
                  <logicTreeBranch branchID="b2">
                    <uncertaintyModel>sm2</uncertaintyModel>
                    <uncertaintyWeight>0.4</uncertaintyWeight>
                  </logicTreeBranch>
                </logicTreeBranchSet>
              </logicTreeBranchingLevel>
            </logicTree>
        """)
        sm = _whatever_sourcemodel()
        exc = self._assert_logic_tree_error(
            'lo', {'lo': lt, 'sm1': sm, 'sm2': sm}, logictree.LogicTreeError)
        self.assertEqual(exc.lineno, 4)
        self.assertEqual(
            exc.message, "branchset bs1 weights sum up to 1.1, not 1",
            "wrong exception message: %s" % exc.message)

    def test_apply_to_nonexistent_branch(self):
        lt = _make_nrml("""\
            <logicTree logicTreeID="lt1">
              <logicTreeBranchingLevel branchingLevelID="bl1">
                <logicTreeBranchSet uncertaintyType="sourceModel"
                                    branchSetID="bs1">
                  <logicTreeBranch branchID="b1">
                    <uncertaintyModel>sm.xml</uncertaintyModel>
                    <uncertaintyWeight>1.0</uncertaintyWeight>
                  </logicTreeBranch>
                </logicTreeBranchSet>
              </logicTreeBranchingLevel>
              <logicTreeBranchingLevel branchingLevelID="bl2">
                <logicTreeBranchSet uncertaintyType="bGRRelative"
                                    branchSetID="bs2"
                                    applyToBranches="mssng">
                  <logicTreeBranch branchID="b2">
                    <uncertaintyModel>123</uncertaintyModel>
                    <uncertaintyWeight>1.0</uncertaintyWeight>
                  </logicTreeBranch>
                </logicTreeBranchSet>
              </logicTreeBranchingLevel>
            </logicTree>
        """)
        sm = _whatever_sourcemodel()
        exc = self._assert_logic_tree_error('lt', {'lt': lt, 'sm.xml': sm},
                                            logictree.LogicTreeError)
        self.assertEqual(exc.lineno, 13)
        self.assertEqual(exc.message, "branch 'mssng' is not yet defined",
                         "wrong exception message: %s" % exc.message)

    def test_apply_to_occupied_branch(self):
        lt = _make_nrml("""\
            <logicTree logicTreeID="lt1">
                <logicTreeBranchSet uncertaintyType="sourceModel"
                                    branchSetID="bs1">
                  <logicTreeBranch branchID="b1">
                    <uncertaintyModel>sm.xml</uncertaintyModel>
                    <uncertaintyWeight>1.0</uncertaintyWeight>
                  </logicTreeBranch>
                </logicTreeBranchSet>
                <logicTreeBranchSet uncertaintyType="bGRRelative"
                                    branchSetID="bs2"
                                    applyToBranches="b1">
                  <logicTreeBranch branchID="b2">
                    <uncertaintyModel>123</uncertaintyModel>
                    <uncertaintyWeight>1.0</uncertaintyWeight>
                  </logicTreeBranch>
                </logicTreeBranchSet>
                <logicTreeBranchSet uncertaintyType="bGRRelative"
                                    branchSetID="bs3"
                                    applyToBranches="b1">
                  <logicTreeBranch branchID="b3">
                    <uncertaintyModel>123</uncertaintyModel>
                    <uncertaintyWeight>1.0</uncertaintyWeight>
                  </logicTreeBranch>
                </logicTreeBranchSet>
            </logicTree>
        """)
        sm = _whatever_sourcemodel()
        exc = self._assert_logic_tree_error('lt', {'lt': lt, 'sm.xml': sm},
                                            logictree.LogicTreeError)
        error = "branch 'b1' already has child branchset"
        self.assertEqual(exc.message, error,
                         "wrong exception message: %s" % exc.message)

    def test_ab_gr_absolute_wrong_format(self):
        lt = _make_nrml("""\
            <logicTree logicTreeID="lt1">
              <logicTreeBranchingLevel branchingLevelID="bl1">
                <logicTreeBranchSet uncertaintyType="sourceModel"
                                    branchSetID="bs1">
                  <logicTreeBranch branchID="b1">
                    <uncertaintyModel>sm.xml</uncertaintyModel>
                    <uncertaintyWeight>1.0</uncertaintyWeight>
                  </logicTreeBranch>
                </logicTreeBranchSet>
              </logicTreeBranchingLevel>
              <logicTreeBranchingLevel branchingLevelID="bl2">
                <logicTreeBranchSet uncertaintyType="abGRAbsolute"
                                    applyToSources="src01"
                                    branchSetID="bs2">
                  <logicTreeBranch branchID="b2">
                    <uncertaintyModel>123.45</uncertaintyModel>
                    <uncertaintyWeight>1.0</uncertaintyWeight>
                  </logicTreeBranch>
                </logicTreeBranchSet>
              </logicTreeBranchingLevel>
            </logicTree>
        """)

        sm = _whatever_sourcemodel()

        exc = self._assert_logic_tree_error('lt', {'lt': lt, 'sm.xml': sm},
                                            logictree.LogicTreeError)
        self.assertEqual(exc.lineno, 17, exc)
        error = "expected a pair of floats separated by space"
        self.assertEqual(exc.message, error,
                         "wrong exception message: %s" % exc.message)

    def test_b_gr_relative_wrong_format(self):
        lt = _make_nrml("""\
            <logicTree logicTreeID="lt1">
              <logicTreeBranchingLevel branchingLevelID="bl1">
                <logicTreeBranchSet uncertaintyType="sourceModel"
                                    branchSetID="bs1">
                  <logicTreeBranch branchID="b1">
                    <uncertaintyModel>sm.xml</uncertaintyModel>
                    <uncertaintyWeight>1.0</uncertaintyWeight>
                  </logicTreeBranch>
                </logicTreeBranchSet>
              </logicTreeBranchingLevel>
              <logicTreeBranchingLevel branchingLevelID="bl2">
                <logicTreeBranchSet uncertaintyType="bGRRelative"
                                    branchSetID="bs2">
                  <logicTreeBranch branchID="b2">
                    <uncertaintyModel>123.45z</uncertaintyModel>
                    <uncertaintyWeight>1.0</uncertaintyWeight>
                  </logicTreeBranch>
                </logicTreeBranchSet>
              </logicTreeBranchingLevel>
            </logicTree>
        """)
        sm = _whatever_sourcemodel()
        exc = self._assert_logic_tree_error(
            'lt', {'lt': lt, 'sm.xml': sm}, logictree.LogicTreeError)
        self.assertEqual(exc.lineno, 16)
        self.assertEqual(
            exc.message,
            'bGRRelative: expected single float value, got "123.45z"',
            "wrong exception message: %s" % exc.message)

    def test_incremental_mfd_absolute_wrong_format(self):
        lt = _make_nrml("""\
            <logicTree logicTreeID="lt1">
              <logicTreeBranchingLevel branchingLevelID="bl1">
                <logicTreeBranchSet uncertaintyType="sourceModel"
                                    branchSetID="bs1">
                  <logicTreeBranch branchID="b1">
                    <uncertaintyModel>sm.xml</uncertaintyModel>
                    <uncertaintyWeight>1.0</uncertaintyWeight>
                  </logicTreeBranch>
                </logicTreeBranchSet>
              </logicTreeBranchingLevel>
              <logicTreeBranchingLevel branchingLevelID="bl2">
                <logicTreeBranchSet uncertaintyType="incrementalMFDAbsolute"
                                    branchSetID="bs2">
                  <logicTreeBranch branchID="b2">
                    <uncertaintyModel>
                        <incrementalMFD binWidth="0.1" minMag="8.0">
                            <occurRates>-0.01 0.005</occurRates>
                        </incrementalMFD>
                    </uncertaintyModel>
                    <uncertaintyWeight>1.0</uncertaintyWeight>
                  </logicTreeBranch>
                </logicTreeBranchSet>
              </logicTreeBranchingLevel>
            </logicTree>
        """)
        sm = _whatever_sourcemodel()
        with self.assertRaises(ValueError) as arc:
            _TestableSourceModelLogicTree(
                'lt', {'lt': lt, 'sm.xml': sm})
        self.assertIn(
            "Could not convert occurRates->positivefloats: "
            "float -0.01 < 0, line 18", str(arc.exception))

    def test_simple_fault_geometry_absolute_wrong_format(self):
        lt = _make_nrml("""\
            <logicTree logicTreeID="lt1">
              <logicTreeBranchingLevel branchingLevelID="bl1">
                <logicTreeBranchSet uncertaintyType="sourceModel"
                                    branchSetID="bs1">
                  <logicTreeBranch branchID="b1">
                    <uncertaintyModel>sm.xml</uncertaintyModel>
                    <uncertaintyWeight>1.0</uncertaintyWeight>
                  </logicTreeBranch>
                </logicTreeBranchSet>
              </logicTreeBranchingLevel>
              <logicTreeBranchingLevel branchingLevelID="bl2">
                <logicTreeBranchSet
                   uncertaintyType="simpleFaultGeometryAbsolute"
                   branchSetID="bs1"
                   applyToSources="src01">
                  <logicTreeBranch branchID="b2">
                    <uncertaintyModel>
                        <simpleFaultGeometry spacing="1.0">
                            <gml:LineString>
                                <gml:posList>
                                    -121.8229 wrong -122.0388 37.8771
                                </gml:posList>
                            </gml:LineString>
                            <dip>
                                45.0
                            </dip>
                            <upperSeismoDepth>
                                10.0
                            </upperSeismoDepth>
                            <lowerSeismoDepth>
                                20.0
                            </lowerSeismoDepth>
                        </simpleFaultGeometry>
                    </uncertaintyModel>
                    <uncertaintyWeight>1.0</uncertaintyWeight>
                  </logicTreeBranch>
                </logicTreeBranchSet>
              </logicTreeBranchingLevel>
            </logicTree>
        """)
        sm = _whatever_sourcemodel()
        exc = self._assert_logic_tree_error(
            'lt', {'lt': lt, 'sm.xml': sm}, ValueError)
        self.assertIn("Found a non-float in -121.8229 wrong "
                      "-122.0388 37.8771: 'wrong' is not a float",
                      str(exc))

    def test_complex_fault_geometry_absolute_wrong_format(self):
        lt = _make_nrml("""\
            <logicTree logicTreeID="lt1">
              <logicTreeBranchingLevel branchingLevelID="bl1">
                <logicTreeBranchSet uncertaintyType="sourceModel"
                                    branchSetID="bs1">
                  <logicTreeBranch branchID="b1">
                    <uncertaintyModel>sm.xml</uncertaintyModel>
                    <uncertaintyWeight>1.0</uncertaintyWeight>
                  </logicTreeBranch>
                </logicTreeBranchSet>
              </logicTreeBranchingLevel>
              <logicTreeBranchingLevel branchingLevelID="bl2">
                <logicTreeBranchSet
                   uncertaintyType="complexFaultGeometryAbsolute"
                   branchSetID="bs1"
                   applyToSources="src01">
                  <logicTreeBranch branchID="b2">
                    <uncertaintyModel>
                        <complexFaultGeometry spacing="5.0">
                            <faultTopEdge>
                                <gml:LineString>
                                    <gml:posList>
                                        0.0 0.0 0.0 1.0 0.0 0.0
                                    </gml:posList>
                                </gml:LineString>
                            </faultTopEdge>
                            <faultBottomEdge>
                                <gml:LineString>
                                    <gml:posList>
                                        0.0 -0.1 0.0 1.0 wrong 0.0
                                    </gml:posList>
                                </gml:LineString>
                            </faultBottomEdge>
                        </complexFaultGeometry>
                    </uncertaintyModel>
                    <uncertaintyWeight>1.0</uncertaintyWeight>
                  </logicTreeBranch>
                </logicTreeBranchSet>
              </logicTreeBranchingLevel>
            </logicTree>
        """)
        sm = _whatever_sourcemodel()
        exc = self._assert_logic_tree_error(
            'lt', {'lt': lt, 'sm.xml': sm}, ValueError)
        self.assertIn('Could not convert posList->posList: Found a non-float ',
                      str(exc))

    def test_characteristic_fault_planar_geometry_wrong_format(self):
        lt = _make_nrml("""\
            <logicTree logicTreeID="lt1">
              <logicTreeBranchingLevel branchingLevelID="bl1">
                <logicTreeBranchSet uncertaintyType="sourceModel"
                                    branchSetID="bs1">
                  <logicTreeBranch branchID="b1">
                    <uncertaintyModel>sm.xml</uncertaintyModel>
                    <uncertaintyWeight>1.0</uncertaintyWeight>
                  </logicTreeBranch>
                </logicTreeBranchSet>
              </logicTreeBranchingLevel>
              <logicTreeBranchingLevel branchingLevelID="bl2">
                <logicTreeBranchSet
                  uncertaintyType="characteristicFaultGeometryAbsolute"
                  branchSetID="bs1"
                  applyToSources="src01">
                  <logicTreeBranch branchID="b2">
                    <uncertaintyModel>
                        <surface>
                            <planarSurface
                            dip="9.696547068"
                            strike="89.98254582"
                            spacing="1.0"
                            >
                                <topLeft depth="21.0" lat="1.0" lon="-1.0"/>
                                <topRight depth="21.0" lat="rubbish" lon="1.0"/>
                                <bottomLeft depth="59.0" lat="-1.0" lon="-1.0"/>
                                <bottomRight depth="59.0" lat="-1.0" lon="1.0"/>
                            </planarSurface>
                        </surface>
                    </uncertaintyModel>
                    <uncertaintyWeight>1.0</uncertaintyWeight>
                  </logicTreeBranch>
                </logicTreeBranchSet>
              </logicTreeBranchingLevel>
            </logicTree>
        """)
        sm = _whatever_sourcemodel()
        exc = self._assert_logic_tree_error(
            'lt', {'lt': lt, 'sm.xml': sm}, ValueError)
        self.assertIn('Could not convert lat->latitude', str(exc))

    def test_characteristic_fault_simple_geometry_wrong_format(self):
        lt = _make_nrml("""\
            <logicTree logicTreeID="lt1">
              <logicTreeBranchingLevel branchingLevelID="bl1">
                <logicTreeBranchSet uncertaintyType="sourceModel"
                                    branchSetID="bs1">
                  <logicTreeBranch branchID="b1">
                    <uncertaintyModel>sm.xml</uncertaintyModel>
                    <uncertaintyWeight>1.0</uncertaintyWeight>
                  </logicTreeBranch>
                </logicTreeBranchSet>
              </logicTreeBranchingLevel>
              <logicTreeBranchingLevel branchingLevelID="bl2">
                <logicTreeBranchSet
                   uncertaintyType="characteristicFaultGeometryAbsolute"
                   branchSetID="bs1"
                   applyToSources="src01">
                  <logicTreeBranch branchID="b2">
                    <uncertaintyModel>
                        <surface>
                            <simpleFaultGeometry spacing="1.0">
                                <gml:LineString>
                                    <gml:posList>
                                        -121.8229 wrong -122.0388 37.8771
                                    </gml:posList>
                                </gml:LineString>
                                <dip>
                                    45.0
                                </dip>
                                <upperSeismoDepth>
                                    10.0
                                </upperSeismoDepth>
                                <lowerSeismoDepth>
                                    20.0
                                </lowerSeismoDepth>
                            </simpleFaultGeometry>
                        </surface>
                    </uncertaintyModel>
                    <uncertaintyWeight>1.0</uncertaintyWeight>
                  </logicTreeBranch>
                </logicTreeBranchSet>
              </logicTreeBranchingLevel>
            </logicTree>
        """)
        sm = _whatever_sourcemodel()
        exc = self._assert_logic_tree_error(
            'lt', {'lt': lt, 'sm.xml': sm}, ValueError)
        self.assertIn('Could not convert posList->posList: Found a non-float',
                      str(exc))

    def test_characteristic_fault_complex_geometry_wrong_format(self):
        lt = _make_nrml("""\
            <logicTree logicTreeID="lt1">
              <logicTreeBranchingLevel branchingLevelID="bl1">
                <logicTreeBranchSet uncertaintyType="sourceModel"
                                    branchSetID="bs1">
                  <logicTreeBranch branchID="b1">
                    <uncertaintyModel>sm.xml</uncertaintyModel>
                    <uncertaintyWeight>1.0</uncertaintyWeight>
                  </logicTreeBranch>
                </logicTreeBranchSet>
              </logicTreeBranchingLevel>
              <logicTreeBranchingLevel branchingLevelID="bl2">
                <logicTreeBranchSet
                   uncertaintyType="characteristicFaultGeometryAbsolute"
                   branchSetID="bs1"
                   applyToSources="src01">
                  <logicTreeBranch branchID="b2">
                    <uncertaintyModel>
                        <surface>
                            <complexFaultGeometry spacing="5.0">
                                <faultTopEdge>
                                    <gml:LineString>
                                        <gml:posList>
                                            0.0 0.0 0.0 1.0 0.0 0.0
                                        </gml:posList>
                                    </gml:LineString>
                                </faultTopEdge>
                                <faultBottomEdge>
                                    <gml:LineString>
                                        <gml:posList>
                                            0.0 -0.1 0.0 1.0 wrong 0.0
                                        </gml:posList>
                                    </gml:LineString>
                                </faultBottomEdge>
                            </complexFaultGeometry>
                        </surface>
                    </uncertaintyModel>
                    <uncertaintyWeight>1.0</uncertaintyWeight>
                  </logicTreeBranch>
                </logicTreeBranchSet>
              </logicTreeBranchingLevel>
            </logicTree>
        """)
        sm = _whatever_sourcemodel()
        exc = self._assert_logic_tree_error(
            'lt', {'lt': lt, 'sm.xml': sm}, ValueError)
        self.assertIn('Could not convert posList->posList: Found a non-float',
                      str(exc))

    def test_characteristic_fault_invalid_geometry(self):
        lt = _make_nrml("""\
            <logicTree logicTreeID="lt1">
              <logicTreeBranchingLevel branchingLevelID="bl1">
                <logicTreeBranchSet uncertaintyType="sourceModel"
                                    branchSetID="bs1">
                  <logicTreeBranch branchID="b1">
                    <uncertaintyModel>sm.xml</uncertaintyModel>
                    <uncertaintyWeight>1.0</uncertaintyWeight>
                  </logicTreeBranch>
                </logicTreeBranchSet>
              </logicTreeBranchingLevel>
              <logicTreeBranchingLevel branchingLevelID="bl2">
                <logicTreeBranchSet uncertaintyType="characteristicFaultGeometryAbsolute"
                                    branchSetID="bs2"
                                    applyToSources="src01">
                  <logicTreeBranch branchID="b2">
                    <uncertaintyModel>
                        <surface>
                            <badFaultGeometry spacing="5.0">XXX</badFaultGeometry>
                        </surface>
                    </uncertaintyModel>
                    <uncertaintyWeight>1.0</uncertaintyWeight>
                  </logicTreeBranch>
                </logicTreeBranchSet>
              </logicTreeBranchingLevel>
            </logicTree>
        """)
        sm = _whatever_sourcemodel()
        exc = self._assert_logic_tree_error('lt', {'lt': lt, 'sm.xml': sm},
                                            logictree.LogicTreeError)
        self.assertEqual(
            exc.message,
            "Surface geometry type not recognised",
            "wrong exception message: %s" % exc.message)

    def test_source_model_invalid_xml(self):
        lt = _make_nrml("""\
            <logicTree logicTreeID="lt1">
              <logicTreeBranchingLevel branchingLevelID="bl1">
                <logicTreeBranchSet uncertaintyType="sourceModel"
                                    branchSetID="bs1">
                  <logicTreeBranch branchID="b1">
                    <uncertaintyModel>sm.xml</uncertaintyModel>
                    <uncertaintyWeight>1.0</uncertaintyWeight>
                  </logicTreeBranch>
                </logicTreeBranchSet>
              </logicTreeBranchingLevel>
            </logicTree>
        """)
        sm = """ololo"""

        self._assert_logic_tree_error(
            'sm', {'lt': lt, 'sm': sm}, ExpatError, exc_filename='sm')

    def test_apply_to_branches(self):
        smlt = _make_nrml("""\
            <logicTree logicTreeID="lt1">
                <logicTreeBranchSet uncertaintyType="sourceModel"
                                    branchSetID="bs1">
                  <logicTreeBranch branchID="b1">
                    <uncertaintyModel>sm1.xml</uncertaintyModel>
                    <uncertaintyWeight>0.5</uncertaintyWeight>
                  </logicTreeBranch>
                  <logicTreeBranch branchID="b2">
                    <uncertaintyModel>sm2.xml</uncertaintyModel>
                    <uncertaintyWeight>0.5</uncertaintyWeight>
                  </logicTreeBranch>
                </logicTreeBranchSet>
                <logicTreeBranchSet uncertaintyType="abGRAbsolute"
                                    branchSetID="bs2" applyToSources="src01"
                                    applyToBranches="b1">
                  <logicTreeBranch branchID="b3">
                    <uncertaintyModel>1 2</uncertaintyModel>
                    <uncertaintyWeight>1.0</uncertaintyWeight>
                  </logicTreeBranch>
                </logicTreeBranchSet>
                <logicTreeBranchSet uncertaintyType="abGRAbsolute"
                                    branchSetID="bs3" applyToSources="src01"
                                    applyToBranches="b2">
                  <logicTreeBranch branchID="b4">
                    <uncertaintyModel>1 2</uncertaintyModel>
                    <uncertaintyWeight>1.0</uncertaintyWeight>
                  </logicTreeBranch>
                </logicTreeBranchSet>
            </logicTree>
        """)
        sm = _whatever_sourcemodel()
        lt = _TestableSourceModelLogicTree(
            'lt', {'lt': smlt, 'sm1.xml': sm, 'sm2.xml': sm})
        self.assertEqual(
            str(lt), '<_TestableSourceModelLogicTree<sourceModel(2)>>')

    def test_gmpe_uncertainty(self):
        lt = _make_nrml("""\
            <logicTree logicTreeID="lt1">
              <logicTreeBranchingLevel branchingLevelID="bl1">
                <logicTreeBranchSet uncertaintyType="sourceModel"
                                    branchSetID="bs1">
                  <logicTreeBranch branchID="b1">
                    <uncertaintyModel>sm.xml</uncertaintyModel>
                    <uncertaintyWeight>1.0</uncertaintyWeight>
                  </logicTreeBranch>
                </logicTreeBranchSet>
              </logicTreeBranchingLevel>
              <logicTreeBranchingLevel branchingLevelID="bl2">
                <logicTreeBranchSet uncertaintyType="gmpeModel"
                                    branchSetID="bs2">
                  <logicTreeBranch branchID="b2">
                    <uncertaintyModel>CL_2002_AttenRel</uncertaintyModel>
                    <uncertaintyWeight>1.0</uncertaintyWeight>
                  </logicTreeBranch>
                </logicTreeBranchSet>
              </logicTreeBranchingLevel>
            </logicTree>
        """)
        sm = _whatever_sourcemodel()
        exc = self._assert_logic_tree_error(
            'lt', {'lt': lt, 'sm.xml': sm}, logictree.LogicTreeError)
        self.assertEqual(exc.lineno, 13)
        error = 'uncertainty of type "gmpeModel" is not allowed ' \
                'in source model logic tree'
        self.assertEqual(exc.message, error,
                         "wrong exception message: %s" % exc.message)

    def test_referencing_nonexistent_source(self):
        lt = _make_nrml("""\
            <logicTree logicTreeID="lt1">
              <logicTreeBranchingLevel branchingLevelID="bl1">
                <logicTreeBranchSet uncertaintyType="sourceModel"
                                    branchSetID="bs1">
                  <logicTreeBranch branchID="b1">
                    <uncertaintyModel>sm.xml</uncertaintyModel>
                    <uncertaintyWeight>1.0</uncertaintyWeight>
                  </logicTreeBranch>
                </logicTreeBranchSet>
              </logicTreeBranchingLevel>
              <logicTreeBranchingLevel branchingLevelID="bl2">
                <logicTreeBranchSet uncertaintyType="maxMagGRRelative"
                                    branchSetID="bs1"
                                    applyToSources="bzzz">
                  <logicTreeBranch branchID="b2">
                    <uncertaintyModel>123</uncertaintyModel>
                    <uncertaintyWeight>1.0</uncertaintyWeight>
                  </logicTreeBranch>
                </logicTreeBranchSet>
              </logicTreeBranchingLevel>
            </logicTree>
        """)
        sm = _whatever_sourcemodel()
        exc = self._assert_logic_tree_error('lt', {'lt': lt, 'sm.xml': sm},
                                            logictree.LogicTreeError)
        self.assertEqual(exc.lineno, 13)
        error = "source with id 'bzzz' is not defined in source models"
        self.assertEqual(exc.message, error,
                         "wrong exception message: %s" % exc.message)

    def test_referencing_nonexistent_tectonic_region_type(self):
        lt = _make_nrml("""\
            <logicTree logicTreeID="lt1">
              <logicTreeBranchingLevel branchingLevelID="bl1">
                <logicTreeBranchSet uncertaintyType="sourceModel"
                                    branchSetID="bs1">
                  <logicTreeBranch branchID="b1">
                    <uncertaintyModel>sm.xml</uncertaintyModel>
                    <uncertaintyWeight>1.0</uncertaintyWeight>
                  </logicTreeBranch>
                </logicTreeBranchSet>
              </logicTreeBranchingLevel>
              <logicTreeBranchingLevel branchingLevelID="bl2">
                <logicTreeBranchSet uncertaintyType="maxMagGRRelative"
                                    branchSetID="bs1"
                                    applyToTectonicRegionType="Volcanic">
                  <logicTreeBranch branchID="b2">
                    <uncertaintyModel>123</uncertaintyModel>
                    <uncertaintyWeight>1.0</uncertaintyWeight>
                  </logicTreeBranch>
                </logicTreeBranchSet>
              </logicTreeBranchingLevel>
            </logicTree>
        """)
        sm = _whatever_sourcemodel()
        exc = self._assert_logic_tree_error('lt', {'lt': lt, 'sm.xml': sm},
                                            logictree.LogicTreeError)
        self.assertEqual(exc.lineno, 13)
        error = "source models don't define sources of " \
                "tectonic region type 'Volcanic'"
        self.assertEqual(exc.message, error,
                         "wrong exception message: %s" % exc.message)

    def test_more_than_one_filters_on_one_branchset(self):
        lt = _make_nrml("""\
            <logicTree logicTreeID="lt1">
              <logicTreeBranchingLevel branchingLevelID="bl1">
                <logicTreeBranchSet uncertaintyType="sourceModel"
                                    branchSetID="bs1">
                  <logicTreeBranch branchID="b1">
                    <uncertaintyModel>sm.xml</uncertaintyModel>
                    <uncertaintyWeight>1.0</uncertaintyWeight>
                  </logicTreeBranch>
                </logicTreeBranchSet>
              </logicTreeBranchingLevel>
              <logicTreeBranchingLevel branchingLevelID="bl2">
                <logicTreeBranchSet uncertaintyType="maxMagGRRelative"
                            branchSetID="bs1"
                            applyToTectonicRegionType="Active Shallow Crust"
                            applyToSources="src01">
                  <logicTreeBranch branchID="b2">
                    <uncertaintyModel>123</uncertaintyModel>
                    <uncertaintyWeight>1.0</uncertaintyWeight>
                  </logicTreeBranch>
                </logicTreeBranchSet>
              </logicTreeBranchingLevel>
            </logicTree>
        """)
        sm = _whatever_sourcemodel()
        exc = self._assert_logic_tree_error('lt', {'lt': lt, 'sm.xml': sm},
                                            logictree.LogicTreeError)
        self.assertEqual(exc.lineno, 13)
        error = 'only one filter is allowed per branchset'
        self.assertEqual(exc.message, error,
                         "wrong exception message: %s" % exc.message)

    def test_duplicated_values(self):
        sm = _whatever_sourcemodel()
        lt = _make_nrml("""\
        <logicTree>
         <logicTreeBranchSet uncertaintyType="sourceModel"
                             branchSetID="bs1">
            <logicTreeBranch branchID="b1">
              <uncertaintyModel>sm.xml</uncertaintyModel>
              <uncertaintyWeight>1.0</uncertaintyWeight>
            </logicTreeBranch>
          </logicTreeBranchSet>
          <logicTreeBranchSet branchSetID="bs2" uncertaintyType="bGRRelative">
            <logicTreeBranch branchID="b71">
                 <uncertaintyModel> 7.7 </uncertaintyModel>
                 <uncertaintyWeight>0.333</uncertaintyWeight>
             </logicTreeBranch>
             <logicTreeBranch branchID="b72">
                 <uncertaintyModel> 7.695 </uncertaintyModel>
                 <uncertaintyWeight>0.333</uncertaintyWeight>
             </logicTreeBranch>
             <logicTreeBranch branchID="b73">
                 <uncertaintyModel> 7.7 </uncertaintyModel>
                 <uncertaintyWeight>0.334</uncertaintyWeight>
            </logicTreeBranch>
          </logicTreeBranchSet>
        </logicTree>
        """)
        exc = self._assert_logic_tree_error(
            'lt', {'lt': lt, 'sm.xml': sm}, logictree.LogicTreeError)
        self.assertIn('duplicate values in uncertaintyModel: 7.7 7.695 7.7',
                      str(exc))


class SourceModelLogicTreeTestCase(unittest.TestCase):
    def assert_branch_equal(self, branch, branch_id, weight_str, value,
                            bset_args=None):
        self.assertEqual(type(branch), logictree.Branch)
        self.assertEqual(branch.branch_id, branch_id)
        self.assertEqual(branch.weight, float(weight_str))
        self.assertEqual(branch.value, value)
        if bset_args:
            self.assert_branchset_equal(branch.bset, *bset_args)
        else:
            self.assertTrue(branch.is_leaf())

    def assert_branchset_equal(self, branchset, uncertainty_type, filters,
                               branches_args):
        self.assertEqual(type(branchset), logictree.BranchSet)
        self.assertEqual(branchset.uncertainty_type, uncertainty_type)
        self.assertEqual(branchset.filters, filters)
        self.assertEqual(len(branchset.branches), len(branches_args))
        for branch, args in zip(branchset.branches, branches_args):
            self.assert_branch_equal(branch, *args)

    def test_only_source_models(self):
        source_model_logic_tree = _make_nrml("""\
        <logicTree logicTreeID="lt1">
            <logicTreeBranchingLevel branchingLevelID="bl1">
                <logicTreeBranchSet uncertaintyType="sourceModel"
                                    branchSetID="bs1">
                    <logicTreeBranch branchID="b1">
                        <uncertaintyModel>sm1.xml</uncertaintyModel>
                        <uncertaintyWeight>0.6</uncertaintyWeight>
                    </logicTreeBranch>
                    <logicTreeBranch branchID="b2">
                        <uncertaintyModel>sm2.xml</uncertaintyModel>
                        <uncertaintyWeight>0.4</uncertaintyWeight>
                    </logicTreeBranch>
                </logicTreeBranchSet>
            </logicTreeBranchingLevel>
        </logicTree>
        """)
        sm = _whatever_sourcemodel()
        lt = _TestableSourceModelLogicTree(
            'lt',
            {'lt': source_model_logic_tree, 'sm1.xml': sm, 'sm2.xml': sm})
        self.assert_branchset_equal(lt.root_branchset, 'sourceModel', {},
                                    [('b1', '0.6', 'sm1.xml'),
                                     ('b2', '0.4', 'sm2.xml')])

    def test_two_levels(self):
        source_model_logic_tree = _make_nrml("""\
        <logicTree logicTreeID="lt1">
            <logicTreeBranchingLevel branchingLevelID="bl1">
                <logicTreeBranchSet uncertaintyType="sourceModel"
                                    branchSetID="bs1">
                    <logicTreeBranch branchID="b1">
                        <uncertaintyModel>sm.xml</uncertaintyModel>
                        <uncertaintyWeight>1.0</uncertaintyWeight>
                    </logicTreeBranch>
                </logicTreeBranchSet>
            </logicTreeBranchingLevel>
            <logicTreeBranchingLevel branchingLevelID="bl2">
                <logicTreeBranchSet uncertaintyType="maxMagGRRelative"
                                    branchSetID="bs2">
                    <logicTreeBranch branchID="b2">
                        <uncertaintyModel>123</uncertaintyModel>
                        <uncertaintyWeight>0.6</uncertaintyWeight>
                    </logicTreeBranch>
                    <logicTreeBranch branchID="b3">
                        <uncertaintyModel>-123</uncertaintyModel>
                        <uncertaintyWeight>0.4</uncertaintyWeight>
                    </logicTreeBranch>
                </logicTreeBranchSet>
            </logicTreeBranchingLevel>
        </logicTree>
        """)
        sm = _whatever_sourcemodel()
        lt = _TestableSourceModelLogicTree(
            'lt', {'lt': source_model_logic_tree, 'sm.xml': sm})
        self.assert_branchset_equal(lt.root_branchset,
                                    'sourceModel', {},
                                    [('b1', '1.0', 'sm.xml',
                                      ('maxMagGRRelative', {},
                                       [('b2', '0.6', +123),
                                        ('b3', '0.4', -123)])
                                      )])

    def test_filters(self):
        source_model_logic_tree = _make_nrml("""\
        <logicTree logicTreeID="lt1">
            <logicTreeBranchingLevel branchingLevelID="bl1">
                <logicTreeBranchSet uncertaintyType="sourceModel"
                                    branchSetID="bs1">
                    <logicTreeBranch branchID="b1">
                        <uncertaintyModel>sm.xml</uncertaintyModel>
                        <uncertaintyWeight>1.0</uncertaintyWeight>
                    </logicTreeBranch>
                </logicTreeBranchSet>
            </logicTreeBranchingLevel>
            <logicTreeBranchingLevel branchingLevelID="bl2">
                <logicTreeBranchSet uncertaintyType="abGRAbsolute"
                                    branchSetID="bs2"
                                    applyToSources="src01">
                    <logicTreeBranch branchID="b2">
                        <uncertaintyModel>100 500</uncertaintyModel>
                        <uncertaintyWeight>0.9</uncertaintyWeight>
                    </logicTreeBranch>
                    <logicTreeBranch branchID="b3">
                        <uncertaintyModel>-1.23 +0.1</uncertaintyModel>
                        <uncertaintyWeight>0.1</uncertaintyWeight>
                    </logicTreeBranch>
                </logicTreeBranchSet>
            </logicTreeBranchingLevel>
        </logicTree>
        """)
        sm = _whatever_sourcemodel()
        lt = _TestableSourceModelLogicTree(
            'lt', {'lt': source_model_logic_tree, 'sm.xml': sm})
        self.assert_branchset_equal(
            lt.root_branchset,
            'sourceModel', {},
            [('b1', '1.0', 'sm.xml',
              ('abGRAbsolute', {'applyToSources': ['src01']},
               [('b2', '0.9', (100, 500)),
                ('b3', '0.1', (-1.23, +0.1))])
              )])

    def test_apply_to_branches(self):
        source_model_logic_tree = _make_nrml("""\
        <logicTree logicTreeID="lt1">
                <logicTreeBranchSet uncertaintyType="sourceModel"
                                    branchSetID="bs1">
                    <logicTreeBranch branchID="sb1">
                        <uncertaintyModel>sm1.xml</uncertaintyModel>
                        <uncertaintyWeight>0.6</uncertaintyWeight>
                    </logicTreeBranch>
                    <logicTreeBranch branchID="sb2">
                        <uncertaintyModel>sm2.xml</uncertaintyModel>
                        <uncertaintyWeight>0.3</uncertaintyWeight>
                    </logicTreeBranch>
                    <logicTreeBranch branchID="sb3">
                        <uncertaintyModel>sm3.xml</uncertaintyModel>
                        <uncertaintyWeight>0.1</uncertaintyWeight>
                    </logicTreeBranch>
                </logicTreeBranchSet>
                <logicTreeBranchSet uncertaintyType="bGRRelative"
                                    branchSetID="bs2"
                                    applyToBranches="sb1 sb3">
                    <logicTreeBranch branchID="b2">
                        <uncertaintyModel>+1</uncertaintyModel>
                        <uncertaintyWeight>1.0</uncertaintyWeight>
                    </logicTreeBranch>
                </logicTreeBranchSet>
                <logicTreeBranchSet uncertaintyType="maxMagGRAbsolute"
                                    branchSetID="bs3"
                                    applyToSources="src01"
                                    applyToBranches="sb2">
                    <logicTreeBranch branchID="b3">
                        <uncertaintyModel>-3</uncertaintyModel>
                        <uncertaintyWeight>1.0</uncertaintyWeight>
                    </logicTreeBranch>
                </logicTreeBranchSet>
        </logicTree>
        """)
        sm = _whatever_sourcemodel()
        lt = _TestableSourceModelLogicTree(
            'lt', {'lt': source_model_logic_tree,
                   'sm1.xml': sm, 'sm2.xml': sm, 'sm3.xml': sm})
        self.assert_branchset_equal(
            lt.root_branchset,
            'sourceModel', {},
            [('sb1', '0.6', 'sm1.xml',
              ('bGRRelative', {'applyToBranches': ['sb1', 'sb3']},
               [('b2', '1.0', +1)]
               )),
             ('sb2', '0.3', 'sm2.xml',
              ('maxMagGRAbsolute', {'applyToSources': ['src01'],
                                    'applyToBranches': ['sb2']},
               [('b3', '1.0', -3)]
               )),
             ('sb3', '0.1', 'sm3.xml',
              ('bGRRelative', {'applyToBranches': ['sb1', 'sb3']},
               [('b2', '1.0', +1)]
               ))
             ]
            )
        sb1, _sb2, sb3 = lt.root_branchset.branches
        self.assertTrue(sb1.bset is sb3.bset)
        self.assertEqual(
            str(lt), '<_TestableSourceModelLogicTree<sourceModel(3)>>')

    def test_comments(self):
        source_model_logic_tree = _make_nrml("""\
        <!-- comment -->
        <logicTree logicTreeID="lt1">
            <!-- comment -->
            <logicTreeBranchingLevel branchingLevelID="bl1">
                <!-- comment -->
                <logicTreeBranchSet uncertaintyType="sourceModel"
                                    branchSetID="bs1">
                    <!-- comment -->
                    <logicTreeBranch branchID="b1">
                        <!-- comment -->
                        <uncertaintyModel>sm.xml</uncertaintyModel>
                        <!-- comment -->
                        <uncertaintyWeight>1.0</uncertaintyWeight>
                        <!-- comment -->
                    </logicTreeBranch>
                    <!-- comment -->
                </logicTreeBranchSet>
                <!-- comment -->
            </logicTreeBranchingLevel>
        <!-- comment -->
        </logicTree>
        <!-- comment -->
        """)
        sm = _whatever_sourcemodel()
        lt = _TestableSourceModelLogicTree(
            'lt', {'lt': source_model_logic_tree, 'sm.xml': sm})
        self.assert_branchset_equal(
            lt.root_branchset, 'sourceModel', {}, [('b1', '1.0', 'sm.xml')])


class SampleTestCase(unittest.TestCase):

    def test_sample(self):
        branches = [logictree.Branch(1, 'A', .2, 'BS'),
                    logictree.Branch(1, 'B', .3, 'BS'),
                    logictree.Branch(1, 'C', .5, 'BS')]
        probs = lt.random(1000, 42, 'early_weights')
        samples = lt.sample(branches, probs, 'early_weights')

        def count(samples, value):
            return sum(s.value == value for s in samples)

        self.assertEqual(count(samples, value='A'), 218)
        self.assertEqual(count(samples, value='B'), 285)
        self.assertEqual(count(samples, value='C'), 497)

    def test_sample_broken_branch_weights(self):
        branches = [logictree.Branch(0, 0, 0.1, 'BS'),
                    logictree.Branch(1, 1, 0.2, 'BS')]
        probs = lt.random(1000, 42, 'early_weights')
        with self.assertRaises(IndexError):
            lt.sample(branches, probs, 'early_weights')

    def test_sample_one_branch(self):
        # always the same branch is returned
        branches = [logictree.Branch(0, 0, 1.0, 'BS')]
        probs = lt.random(1000, 42, 'early_weights')
        bs = lt.sample(branches, probs, 'early_weights')
        for b in bs:
            self.assertEqual(b.branch_id, 0)


class BranchSetEnumerateTestCase(unittest.TestCase):
    def test_enumerate(self):
        b0 = logictree.Branch('0', '0', 0.64, 'BS1')
        b1 = logictree.Branch('1', '1', 0.36, 'BS1')
        b00 = logictree.Branch('0.0', '0.0', 0.33, 'BS2')
        b01 = logictree.Branch('0.1', '0.1', 0.27, 'BS2')
        b02 = logictree.Branch('0.2', '0.2', 0.4, 'BS2')
        b10 = logictree.Branch('1.0', '1.0', 1.0, 'BS3')
        b100 = logictree.Branch('1.0.0', '1.0.0', 0.1, 'BS4')
        b101 = logictree.Branch('1.0.1', '1.0.1', 0.9, 'BS4')
        bs_root = logictree.BranchSet('sourceModel')
        bs_root.branches = [b0, b1]
        bs0 = logictree.BranchSet('sourceModel')
        bs0.branches = [b00, b01, b02]
        bs1 = logictree.BranchSet('sourceModel')
        bs1.branches = [b10]
        b0.bset = bs0
        b1.bset = bs1
        bs10 = logictree.BranchSet('sourceModel')
        bs10.branches = [b100, b101]
        b10.bset = bs10

        def ae(got, expected):
            self.assertAlmostEqual(got[0], expected[0])  # weight
            self.assertEqual(got[1], expected[1])  # branches

        paths = bs_root.enumerate_paths()
        ae(next(paths), (0.2112, [b0, b00]))
        ae(next(paths), (0.1728, [b0, b01]))
        ae(next(paths), (0.256, [b0, b02]))
        ae(next(paths), (0.036, [b1, b10, b100]))
        ae(next(paths), (0.324, [b1, b10, b101]))
        self.assertRaises(StopIteration, lambda: next(paths))

        paths = bs1.enumerate_paths()
        ae(next(paths), (0.1, [b10, b100]))
        ae(next(paths), (0.9, [b10, b101]))
        self.assertRaises(StopIteration, lambda: next(paths))


class BranchSetGetBranchByIdTestCase(unittest.TestCase):
    def test(self):
        bs = logictree.BranchSet('sourceModel')
        b1 = logictree.Branch('1', None, 0.33, 'BS')
        b2 = logictree.Branch('2', None, 0.33, 'BS')
        bbzz = logictree.Branch('bzz', 0.34, None, 'BS')
        bs.branches = [b1, b2, bbzz]
        self.assertIs(bs['1'], b1)
        self.assertIs(bs['2'], b2)
        self.assertIs(bs['bzz'], bbzz)

    def test_nonexistent_branch(self):
        bs = logictree.BranchSet('sourceModel')
        br = logictree.Branch('br', None, 1.0, 'BS')
        bs.branches.append(br)
        self.assertRaises(KeyError, bs.__getitem__, 'bz')


class BranchSetApplyUncertaintyTestCase(unittest.TestCase):
    def setUp(self):
        self.point_source = openquake.hazardlib.source.PointSource(
            source_id='point', name='point',
            tectonic_region_type=
            openquake.hazardlib.const.TRT.ACTIVE_SHALLOW_CRUST,
            mfd=TruncatedGRMFD(a_val=3.1, b_val=0.9, min_mag=5.0,
                               max_mag=6.5, bin_width=0.1),
            nodal_plane_distribution=PMF(
                [(1, openquake.hazardlib.geo.NodalPlane(0.0, 90.0, 0.0))]
            ),
            hypocenter_distribution=PMF([(1, 10)]),
            upper_seismogenic_depth=0.0, lower_seismogenic_depth=10.0,
            magnitude_scaling_relationship=
            openquake.hazardlib.scalerel.PeerMSR(),
            rupture_aspect_ratio=1, location=openquake.hazardlib.geo.Point(
                5, 6),
            rupture_mesh_spacing=1.0,
            temporal_occurrence_model=PoissonTOM(50.)
        )

    def test_relative_uncertainty(self):
        uncertainties = [('maxMagGRRelative', +1),
                         ('bGRRelative', -0.2)]
        for utype, uvalue in uncertainties:
            lt.apply_uncertainty(utype, self.point_source, uvalue)
        self.assertEqual(self.point_source.mfd.max_mag, 6.5 + 1)
        self.assertEqual(self.point_source.mfd.b_val, 0.9 - 0.2)

    def test_relative_mmax_no_balance(self):
        a_val = self.point_source.mfd.a_val
        uncertainties = [('maxMagGRRelativeNoMoBalance', +1)]
        for utype, uvalue in uncertainties:
            lt.apply_uncertainty(utype, self.point_source, uvalue)
        self.assertEqual(self.point_source.mfd.max_mag, 6.5 + 1)
        self.assertEqual(self.point_source.mfd.a_val, a_val)

    def test_absolute_uncertainty(self):
        uncertainties = [('maxMagGRAbsolute', 9),
                         ('abGRAbsolute', (-1, 0.2))]
        for utype, uvalue in uncertainties:
            lt.apply_uncertainty(utype, self.point_source, uvalue)
        self.assertEqual(self.point_source.mfd.max_mag, 9)
        self.assertEqual(self.point_source.mfd.b_val, 0.2)
        self.assertEqual(self.point_source.mfd.a_val, -1)

    def test_absolute_incremental_mfd_uncertainty(self):
        inc_point_source = openquake.hazardlib.source.PointSource(
            source_id='point', name='point',
            tectonic_region_type=
            openquake.hazardlib.const.TRT.ACTIVE_SHALLOW_CRUST,
            mfd=EvenlyDiscretizedMFD(min_mag=8.0, bin_width=0.2,
                                     occurrence_rates=[0.5, 0.1]),
            nodal_plane_distribution=PMF(
                [(1, openquake.hazardlib.geo.NodalPlane(0.0, 90.0, 0.0))]
            ),
            hypocenter_distribution=PMF([(1, 10)]),
            upper_seismogenic_depth=0.0, lower_seismogenic_depth=10.0,
            magnitude_scaling_relationship=
            openquake.hazardlib.scalerel.PeerMSR(),
            rupture_aspect_ratio=1, location=openquake.hazardlib.geo.Point(
                5, 6),
            rupture_mesh_spacing=1.0,
            temporal_occurrence_model=PoissonTOM(50.)
        )
        self.assertEqual(inc_point_source.mfd.min_mag, 8.0)
        self.assertEqual(inc_point_source.mfd.bin_width, 0.2)
        self.assertEqual(inc_point_source.mfd.occurrence_rates[0], 0.5)
        self.assertEqual(inc_point_source.mfd.occurrence_rates[1], 0.1)
        uncertainty, value = ('incrementalMFDAbsolute',
                              (8.5, 0.1, [0.05, 0.01]))
        branchset = logictree.BranchSet(uncertainty)
        lt.apply_uncertainty(
            branchset.uncertainty_type, inc_point_source, value)
        self.assertEqual(inc_point_source.mfd.min_mag, 8.5)
        self.assertEqual(inc_point_source.mfd.bin_width, 0.1)
        self.assertEqual(inc_point_source.mfd.occurrence_rates[0], 0.05)
        self.assertEqual(inc_point_source.mfd.occurrence_rates[1], 0.01)

    def test_set_msr_absolute(self):
        new_msr = openquake.hazardlib.scalerel.WC1994()
        lt.apply_uncertainty('setMSRAbsolute', self.point_source, new_msr)
        self.assertIsInstance(
            self.point_source.magnitude_scaling_relationship,
            openquake.hazardlib.scalerel.WC1994)

    def test_set_lower_seismogenic_depth_absolute(self):
        lt.apply_uncertainty(
            'setLowerSeismDepthAbsolute', self.point_source, 15.0)
        self.assertAlmostEqual(
            self.point_source.lower_seismogenic_depth, 15.0)

    def test_set_upper_seismogenic_depth_absolute(self):
        lt.apply_uncertainty(
            'setUpperSeismDepthAbsolute', self.point_source, 5.0)
        self.assertAlmostEqual(
            self.point_source.upper_seismogenic_depth, 5.0)

    def test_set_lower_seismogenic_depth_relative(self):
        lt.apply_uncertainty(
            'setLowerSeismDepthRelative', self.point_source, 3.0)
        self.assertAlmostEqual(
            self.point_source.lower_seismogenic_depth, 13.0)

    def test_set_upper_seismogenic_depth_relative(self):
        lt.apply_uncertainty(
            'setUpperSeismDepthRelative', self.point_source, 2.0)
        self.assertAlmostEqual(
            self.point_source.upper_seismogenic_depth, 2.0)

    def test_aspect_ratio_absolute_uncertainty(self):
        lt.apply_uncertainty(
            'setAspectRatioAbsolute', self.point_source, 2.0)
        self.assertAlmostEqual(self.point_source.rupture_aspect_ratio, 2.0)

    def test_aspect_ratio_relative_uncertainty(self):
        lt.apply_uncertainty(
            'setAspectRatioRelative', self.point_source, 0.5)
        self.assertAlmostEqual(self.point_source.rupture_aspect_ratio, 1.5)


class BranchSetApplyACMFDUncertaintyTestCase(unittest.TestCase):
    def setUp(self):
        self.source = openquake.hazardlib.source.PointSource(
            source_id='point', name='point',
            tectonic_region_type=
            openquake.hazardlib.const.TRT.ACTIVE_SHALLOW_CRUST,
            mfd=AlternativeCharacteristicMFD(
                min_mag=4.0, max_mag=7.5, bin_width=0.2,
                b_GR=0.8, b_AC=0.3, gamma=0.96,
                delta_m_AC=1.0, total_rate=5.0),
            nodal_plane_distribution=PMF(
                [(1, openquake.hazardlib.geo.NodalPlane(0.0, 90.0, 0.0))]
            ),
            hypocenter_distribution=PMF([(1, 10)]),
            upper_seismogenic_depth=0.0, lower_seismogenic_depth=10.0,
            magnitude_scaling_relationship=
            openquake.hazardlib.scalerel.PeerMSR(),
            rupture_aspect_ratio=1, location=openquake.hazardlib.geo.Point(
                5, 6),
            rupture_mesh_spacing=1.0,
            temporal_occurrence_model=PoissonTOM(50.)
        )

    def test_ac_mfd_b_ac_absolute(self):
        lt.apply_uncertainty('bACAbsolute', self.source, 0.5)
        self.assertEqual(self.source.mfd.b_AC, 0.5)
        # b_GR should be unchanged
        self.assertEqual(self.source.mfd.b_GR, 0.8)

    def test_ac_mfd_b_ac_relative(self):
        old_tmr = self.source.mfd._get_total_moment_rate()
        lt.apply_uncertainty('bACRelative', self.source, 0.1)
        self.assertAlmostEqual(self.source.mfd.b_AC, 0.4)
        # TMR should be preserved
        self.assertAlmostEqual(
            self.source.mfd._get_total_moment_rate(), old_tmr,
            delta=old_tmr * 1E-8)
        # b_GR should be unchanged
        self.assertEqual(self.source.mfd.b_GR, 0.8)

    def test_ac_mfd_b_gr_absolute(self):
        lt.apply_uncertainty('bGRAbsolute', self.source, 1.0)
        self.assertEqual(self.source.mfd.b_GR, 1.0)
        # b_AC should be unchanged
        self.assertEqual(self.source.mfd.b_AC, 0.3)

    def test_ac_mfd_b_gr_relative(self):
        old_tmr = self.source.mfd._get_total_moment_rate()
        lt.apply_uncertainty('bGRRelative', self.source, -0.1)
        self.assertAlmostEqual(self.source.mfd.b_GR, 0.7)
        # TMR should be preserved
        self.assertAlmostEqual(
            self.source.mfd._get_total_moment_rate(), old_tmr,
            delta=old_tmr * 1E-8)
        # b_AC should be unchanged
        self.assertEqual(self.source.mfd.b_AC, 0.3)

    def test_ac_mfd_max_mag_gr_absolute(self):
        lt.apply_uncertainty('maxMagGRAbsolute', self.source, 8.0)
        self.assertEqual(self.source.mfd.max_mag, 8.0)
        # Other parameters should be unchanged
        self.assertEqual(self.source.mfd.b_GR, 0.8)
        self.assertEqual(self.source.mfd.b_AC, 0.3)
        self.assertEqual(self.source.mfd.delta_m_AC, 1.0)

    def test_ac_mfd_max_mag_and_delta_mag_ac_relative(self):
        old_tmr = self.source.mfd._get_total_moment_rate()
        lt.apply_uncertainty(
            'maxMagAndDeltaMagACRelative', self.source, (0.5, 0.2))
        self.assertAlmostEqual(self.source.mfd.max_mag, 8.0)
        self.assertAlmostEqual(self.source.mfd.delta_m_AC, 1.2)
        # TMR should be preserved
        self.assertAlmostEqual(
            self.source.mfd._get_total_moment_rate(), old_tmr,
            delta=old_tmr * 1E-8)
        # b-values should be unchanged
        self.assertEqual(self.source.mfd.b_GR, 0.8)
        self.assertEqual(self.source.mfd.b_AC, 0.3)

    def test_ac_mfd_max_mag_and_delta_mag_ac_relative_no_balance(self):
        old_total_rate = self.source.mfd.total_rate
        lt.apply_uncertainty(
            'maxMagAndDeltaMagACRelativeNoMoBalance', self.source, (0.5, 0.2))
        self.assertAlmostEqual(self.source.mfd.max_mag, 8.0)
        self.assertAlmostEqual(self.source.mfd.delta_m_AC, 1.2)
        # total_rate should NOT have been rescaled
        self.assertEqual(self.source.mfd.total_rate, old_total_rate)
        # b-values should be unchanged
        self.assertEqual(self.source.mfd.b_GR, 0.8)
        self.assertEqual(self.source.mfd.b_AC, 0.3)


class BranchSetApplyGeometryUncertaintyTestCase(unittest.TestCase):
    def setUp(self):
        self.trace = geo.Line([geo.Point(30., 30.), geo.Point(31., 30.)])
        self.fault_source = self._make_simple_fault_source(self.trace, 0.,
                                                           10., 60., 1.)

    def _make_simple_fault_source(self, trace, usd, lsd, dip, spacing):
        return openquake.hazardlib.source.SimpleFaultSource(
            source_id="SFLT0", name="Simple Fault",
            tectonic_region_type="Active Shallow Crust",
            mfd=EvenlyDiscretizedMFD(min_mag=7.0, bin_width=0.1,
                                     occurrence_rates=[0.01]),
            rupture_mesh_spacing=spacing,
            magnitude_scaling_relationship=
            openquake.hazardlib.scalerel.PeerMSR(),
            rupture_aspect_ratio=1.0,
            temporal_occurrence_model=PoissonTOM(50.),
            upper_seismogenic_depth=usd, lower_seismogenic_depth=lsd,
            fault_trace=trace, dip=dip, rake=90.0)

    def _make_complex_fault_source(self, edges, spacing):
        return openquake.hazardlib.source.ComplexFaultSource(
            source_id="CFLT0", name="Complex Fault",
            tectonic_region_type="Active Shallow Crust",
            mfd=EvenlyDiscretizedMFD(min_mag=7.0, bin_width=0.1,
                                     occurrence_rates=[0.01]),
            rupture_mesh_spacing=spacing,
            magnitude_scaling_relationship=
            openquake.hazardlib.scalerel.PeerMSR(),
            rupture_aspect_ratio=1.0,
            temporal_occurrence_model=PoissonTOM(50.),
            edges=edges, rake=90.0)

    def test_simple_fault_dip_relative_uncertainty(self):
        self.assertAlmostEqual(self.fault_source.dip, 60.)
        new_fault_source = deepcopy(self.fault_source)
        utype, uvalue = ('simpleFaultDipRelative', -15.)
        lt.apply_uncertainty(utype, new_fault_source, uvalue)
        self.assertAlmostEqual(new_fault_source.dip, 45.)

    def test_simple_fault_dip_absolute_uncertainty(self):
        self.assertAlmostEqual(self.fault_source.dip, 60.)
        new_fault_source = deepcopy(self.fault_source)
        utype, uvalue = ('simpleFaultDipAbsolute', 55.)
        lt.apply_uncertainty(utype, new_fault_source, uvalue)
        self.assertAlmostEqual(new_fault_source.dip, 55.)

    def test_simple_fault_geometry_uncertainty(self):
        # tested in logictree/case_20
        pass

    def test_complex_fault_geometry_uncertainty(self):
        # tested in logictree/case_20
        pass

    def test_characteristic_fault_planar_geometry_uncertainty(self):
        # tested in logictree/case_20
        pass

    def test_characteristic_fault_simple_geometry_uncertainty(self):
        # tested in logictree/case_20
        pass

    def test_characteristic_fault_complex_geometry_uncertainty(self):
        # tested in logictree/case_20
        pass


class BranchSetFilterTestCase(unittest.TestCase):
    def setUp(self):
        self._set_up_point_source()
        self._set_up_area_source()
        self._set_up_fault_sources()
        self._set_up_characteristic_fault()

    def _mfd(self):
        return TruncatedGRMFD(a_val=3.1, b_val=0.9, min_mag=5.0,
                              max_mag=6.5, bin_width=0.1)

    def _nodal_plane_distribution(self):
        nodal_plane = geo.NodalPlane(0.0, 90.0, 0.0)
        return PMF([(1, nodal_plane)])

    def _hypocenter_distribution(self):
        return PMF([(1, 10)])

    def _set_up_point_source(self):
        source = openquake.hazardlib.source
        trt = openquake.hazardlib.const.TRT
        scalerel = openquake.hazardlib.scalerel
        self.point = source.PointSource(
            source_id='point', name='point',
            tectonic_region_type=trt.ACTIVE_SHALLOW_CRUST,
            mfd=self._mfd(),
            nodal_plane_distribution=self._nodal_plane_distribution(),
            hypocenter_distribution=self._hypocenter_distribution(),
            upper_seismogenic_depth=0.0, lower_seismogenic_depth=10.0,
            magnitude_scaling_relationship=scalerel.PeerMSR(),
            rupture_aspect_ratio=1, location=geo.Point(5, 6),
            rupture_mesh_spacing=1.0,
            temporal_occurrence_model=PoissonTOM(50.))

    def _set_up_area_source(self):
        source = openquake.hazardlib.source
        trt = openquake.hazardlib.const.TRT
        scalerel = openquake.hazardlib.scalerel
        self.area = source.AreaSource(
            source_id='area', name='area',
            tectonic_region_type=trt.ACTIVE_SHALLOW_CRUST,
            mfd=self._mfd(),
            nodal_plane_distribution=self._nodal_plane_distribution(),
            hypocenter_distribution=self._hypocenter_distribution(),
            upper_seismogenic_depth=0.0, lower_seismogenic_depth=10.0,
            magnitude_scaling_relationship=scalerel.PeerMSR(),
            rupture_aspect_ratio=1,
            polygon=geo.Polygon(
                [geo.Point(0, 0), geo.Point(0, 1), geo.Point(1, 0)]),
            area_discretization=10, rupture_mesh_spacing=1.0,
            temporal_occurrence_model=PoissonTOM(50.))

    def _set_up_fault_sources(self):
        source = openquake.hazardlib.source
        trt = openquake.hazardlib.const.TRT
        scalerel = openquake.hazardlib.scalerel
        self.simple_fault = source.SimpleFaultSource(
            source_id='simple_fault', name='simple fault',
            tectonic_region_type=trt.VOLCANIC,
            mfd=self._mfd(),
            upper_seismogenic_depth=0.0, lower_seismogenic_depth=10.0,
            magnitude_scaling_relationship=scalerel.PeerMSR(),
            rupture_aspect_ratio=1, rupture_mesh_spacing=2.0,
            fault_trace=geo.Line([geo.Point(0, 0), geo.Point(1, 1)]),
            dip=45, rake=180,
            temporal_occurrence_model=PoissonTOM(50.))
        self.complex_fault = source.ComplexFaultSource(
            source_id='complex_fault', name='complex fault',
            tectonic_region_type=trt.VOLCANIC,
            mfd=self._mfd(),
            magnitude_scaling_relationship=scalerel.PeerMSR(),
            rupture_aspect_ratio=1, rupture_mesh_spacing=2.0, rake=0,
            edges=[
                geo.Line([geo.Point(0, 0, 1), geo.Point(1, 1, 1)]),
                geo.Line([geo.Point(0, 0, 2), geo.Point(1, 1, 2)]),
            ],
            temporal_occurrence_model=PoissonTOM(50.))

    def _set_up_characteristic_fault(self):
        source = openquake.hazardlib.source
        trt = openquake.hazardlib.const.TRT
        lons = numpy.array([-1., 1., -1., 1.])
        lats = numpy.array([0., 0., 0., 0.])
        depths = numpy.array([0., 0., 10., 10.])
        points = [geo.Point(lon, lat, depth) for lon, lat, depth in
                  zip(lons, lats, depths)]
        self.characteristic_fault = source.CharacteristicFaultSource(
            source_id='characteristic_fault',
            name='characteristic fault',
            tectonic_region_type=trt.VOLCANIC,
            mfd=self._mfd(),
            surface=geo.PlanarSurface(
                strike=0.0, dip=90.0,
                top_left=points[0], top_right=points[1],
                bottom_right=points[3], bottom_left=points[2]
            ),
            rake=0,
            temporal_occurrence_model=PoissonTOM(50.))

    def test_split_segments(self):
        # the segments ID:i of a split source get the uncertainties of ID,
        # while an ID containing a colon, as written in the logic tree,
        # must still match exactly
        seg = deepcopy(self.point)
        seg.source_id = 'point:0'

        def test(ids, source):
            return logictree.BranchSet(
                'maxMagGRAbsolute', filters={'applyToSources': ids}
            ).filter_source(source)

        self.assertTrue(test(['point'], seg))
        self.assertTrue(test(['point:0'], seg))
        self.assertFalse(test(['point:1'], seg))
        self.assertFalse(test([self.area.source_id], seg))
        self.assertTrue(test(['point'], self.point))
        self.assertFalse(test(['point'], self.area))

    def test_unknown_filter(self):
        bs = logictree.BranchSet(
            'maxMagGRAbsolute', filters={'applyToSources': [1], 'foo': 'bar'})
        self.assertRaises(AssertionError, bs.filter_source, None)

    def test_tectonic_region_type(self):
        def test(trt, source):
            return logictree.BranchSet(
                'gmpeModel', filters={'applyToTectonicRegionType': trt}
            ).filter_source(source)

        asc = 'Active Shallow Crust'
        vlc = 'Volcanic'
        ssc = 'Stable Shallow Crust'
        sif = 'Subduction Interface'
        sic = 'Subduction IntraSlab'

        source = self.simple_fault

        source.tectonic_region_type = sic
        for wrong_trt in (asc, vlc, ssc, sif):
            self.assertEqual(test(wrong_trt, source), False)
        self.assertEqual(test(sic, source), True)

        source.tectonic_region_type = vlc
        for wrong_trt in (asc, sic, ssc, sif):
            self.assertEqual(test(wrong_trt, source), False)
        self.assertEqual(test(vlc, source), True)

        source.tectonic_region_type = sif
        for wrong_trt in (asc, vlc, ssc, sic):
            self.assertEqual(test(wrong_trt, source), False)
        self.assertEqual(test(sif, source), True)

        source.tectonic_region_type = ssc
        for wrong_trt in (asc, vlc, sic, sif):
            self.assertEqual(test(wrong_trt, source), False)
        self.assertEqual(test(ssc, source), True)

        source.tectonic_region_type = asc
        for wrong_trt in (sic, vlc, ssc, sif):
            self.assertEqual(test(wrong_trt, source), False)
        self.assertEqual(test(asc, source), True)

    def test_sources(self):
        def test(sources, source, expected_result):
            return self.assertEqual(
                logictree.BranchSet(
                    'maxMagGRAbsolute',
                    filters={'applyToSources': [s.source_id for s in sources]}
                ).filter_source(source),
                expected_result)

        test([self.simple_fault, self.area], self.point, False)
        test([self.simple_fault, self.area], self.area, True)
        test([self.complex_fault, self.simple_fault], self.area, False)
        test([self.area], self.area, True)
        test([self.point, self.simple_fault], self.simple_fault, True)
        test([self.point, self.complex_fault], self.simple_fault, False)


class GsimLogicTreeTestCase(unittest.TestCase):
    def test_existing_data_files(self):
        # Reuse original files only while they match the stored contents.
        custom_tmp = config.directory.custom_tmp
        with TemporaryDirectory() as tmp:
            os.mkdir(os.path.join(tmp, 'tables'))
            original_table = os.path.join(tmp, 'tables',
                                          'Wcrust_rjb_med.hdf5')
            shutil.copy(GMPE_TABLE, original_table)
            xml = os.path.join(tmp, 'gmpe_logic_tree.xml')
            with open(xml, 'w') as f:
                f.write(GMPE_TABLE_LT)
            tree = gsim_lt.GsimLogicTree(xml, ['*'])
            h5path = os.path.join(tmp, 'lt.hdf5')
            with hdf5.File(h5path, 'w') as h5:
                h5['gsim_lt'] = tree
            cache = os.path.join(tmp, 'cache')
            config.directory.custom_tmp = cache
            try:
                # The original table matches the datastore, so it is reused.
                with hdf5.File(h5path, 'r') as h5:
                    restored = h5['gsim_lt']
                restored_table = restored.branches[0].gsim.kwargs[
                    'gmpe_table']
                self.assertEqual(restored_table, original_table)
                self.assertFalse(os.path.exists(cache))
                # A changed original must be replaced by the saved table.
                with open(original_table, 'ab') as f:
                    f.write(b'changed')
                with hdf5.File(h5path, 'r') as h5:
                    restored = h5['gsim_lt']
                restored_table = restored.branches[0].gsim.kwargs[
                    'gmpe_table']
                self.assertTrue(restored_table.startswith(cache + os.sep))
                numpy.testing.assert_array_equal(
                    restored.branches[0].gsim.m_w,
                    tree.branches[0].gsim.m_w)
            finally:
                config.directory.custom_tmp = custom_tmp

    def test_empty_file_option(self):
        model = valid.registry['ZhaoEtAl2016Asc'](volc_arc_file='')
        tree = gsim_lt.GsimLogicTree.from_(model)
        with TemporaryDirectory() as tmp:
            filename = os.path.join(tmp, 'gsim.xml')
            with open(filename, 'wb') as f:
                nrml.write([tree.to_node()], f)
            self.assertEqual(gsim_lt.collect_files(filename), [])
            tree = gsim_lt.GsimLogicTree(filename, ['*'])
            restored = object.__new__(gsim_lt.GsimLogicTree)
            restored.__fromh5__(*tree.__toh5__())
        self.assertEqual(restored.branches[0].gsim, model)

    def _save_table_lt(self, h5path):
        # save a logic tree with a GMPE table in a subdirectory, then remove
        # the original files; returns the magnitudes of the table
        with TemporaryDirectory() as tmp:
            os.mkdir(os.path.join(tmp, 'tables'))
            shutil.copy(GMPE_TABLE, os.path.join(tmp, 'tables'))
            xml = os.path.join(tmp, 'gmpe_logic_tree.xml')
            with open(xml, 'w') as f:
                f.write(GMPE_TABLE_LT)
            tree = gsim_lt.GsimLogicTree(xml, ['*'])
            with hdf5.File(h5path, 'w') as h5:
                h5['gsim_lt'] = tree
            return tree.branches[0].gsim.m_w

    def test_data_files_stored_as_datasets(self):
        # the data files are stored in the datastore and written back when
        # the logic tree is read, so that it works even if the original
        # files are gone, as when the datastore is moved to another machine
        custom_tmp = config.directory.custom_tmp
        with TemporaryDirectory() as out:
            h5path = os.path.join(out, 'lt.hdf5')
            m_w = self._save_table_lt(h5path)
            config.directory.custom_tmp = out
            try:
                with hdf5.File(h5path, 'r') as h5:
                    self.assertEqual(
                        list(h5['gsim_lt/files']),
                        [quote_plus('tables/Wcrust_rjb_med.hdf5')])
                    restored = h5['gsim_lt']
            finally:
                config.directory.custom_tmp = custom_tmp
            path = restored.branches[0].gsim.kwargs['gmpe_table']
            self.assertTrue(path.startswith(out + os.sep), path)
            self.assertTrue(path.endswith(os.path.join(
                'tables', 'Wcrust_rjb_med.hdf5')), path)
            numpy.testing.assert_array_equal(
                restored.branches[0].gsim.m_w, m_w)

    def test_data_files_stored_as_attributes(self):
        # datastores of previous versions store the files as attributes
        custom_tmp = config.directory.custom_tmp
        with TemporaryDirectory() as out:
            h5path = os.path.join(out, 'lt.hdf5')
            m_w = self._save_table_lt(h5path)
            with h5py.File(h5path, 'r') as h5:  # raw access, no __pyclass__
                array = h5['gsim_lt/branches'][()]
                attrs = dict(h5['gsim_lt'].attrs)
                data = h5['gsim_lt/files'][
                    quote_plus('tables/Wcrust_rjb_med.hdf5')][()].tobytes()
            del attrs['files_digest'], attrs['__pyclass__']
            attrs['gmpe_table:tables/Wcrust_rjb_med.hdf5'] = data
            config.directory.custom_tmp = out
            try:
                restored = object.__new__(gsim_lt.GsimLogicTree)
                restored.__fromh5__(array, attrs)
            finally:
                config.directory.custom_tmp = custom_tmp
            numpy.testing.assert_array_equal(
                restored.branches[0].gsim.m_w, m_w)

    def parse_invalid(self, xml, errorclass, errormessage=None):
        if hasattr(xml, 'encode'):
            xml = xml.encode('utf8')
        with self.assertRaises(errorclass) as exc:
            logictree.GsimLogicTree(gettemp(xml), ['Shield'])
        if errormessage is not None:
            self.assertIn(errormessage, str(exc.exception))

    def parse_valid(self, xml, tectonic_region_types=('Shield',)):
        xml = xml.decode('utf-8') if hasattr(xml, 'decode') else xml
        return logictree.GsimLogicTree(gettemp(xml), tectonic_region_types)

    def test_ordinals(self):
        # the ordinals were overwritten by the index of the weights, so all
        # the realizations had ordinal 0 and get_rlzs_by_gsim_dic was wrong
        fname = os.path.join(os.path.dirname(case_05.__file__),
                             'gmpe_logic_tree_MPS19.xml')
        gsim_lt = logictree.GsimLogicTree(fname)
        rlzs = gsim_lt.get_realizations()
        self.assertEqual([rlz.ordinal for rlz in rlzs], list(range(12)))
        for rlzs_by_gsim in gsim_lt.get_rlzs_by_gsim_dic().values():
            # each realization uses a single GSIM for each TRT
            ordinals = numpy.concatenate(list(rlzs_by_gsim.values()))
            self.assertEqual(sorted(ordinals), list(range(12)))

    def test_default_imt_weights(self):
        xml = _make_nrml("""\
        <logicTree logicTreeID="lt1">
            <logicTreeBranchSet uncertaintyType="gmpeModel"
                                branchSetID="bs1"
                                applyToTectonicRegionType="Shield">
                <logicTreeBranch branchID="b1">
                    <uncertaintyModel>SadighEtAl1997</uncertaintyModel>
                    <uncertaintyWeight>0.6</uncertaintyWeight>
                    <uncertaintyWeight imt="PGA">0.6</uncertaintyWeight>
                    <uncertaintyWeight imt="SA(1.0)">0.6</uncertaintyWeight>
                </logicTreeBranch>
                <logicTreeBranch branchID="b2">
                    <uncertaintyModel>ToroEtAl2002</uncertaintyModel>
                    <uncertaintyWeight>0.4</uncertaintyWeight>
                </logicTreeBranch>
            </logicTreeBranchSet>
        </logicTree>""")
        rlzs = self.parse_valid(xml).get_realizations()
        numpy.testing.assert_allclose(rlzs[0].weight, [0.6, 0.6, 0.6])
        numpy.testing.assert_allclose(rlzs[1].weight, [0.4, 0.4, 0.4])

    def test_not_xml(self):
        self.parse_invalid('xxx', ExpatError)
        self.parse_invalid('<?xml foo bar baz', ExpatError)

    def test_invalid_schema(self):
        xml = _make_nrml("""\
            <logicTreeSet>
                <logicTree logicTreeID="lt1"/>
            </logicTreeSet>
        """)
        self.parse_invalid(xml, AttributeError,
                           "No subnode named 'logicTree' found in 'nrml'")

    def test_not_a_gsim_logic_tree(self):
        xml = _make_nrml("""\
            <logicTree logicTreeID="lt1">
              <logicTreeBranchingLevel branchingLevelID="bl1">
                <logicTreeBranchSet uncertaintyType="gmpeModel"
                                    branchSetID="bs1">
                  <logicTreeBranch branchID="b1">
                    <uncertaintyModel>+100</uncertaintyModel>
                    <uncertaintyWeight>1.0</uncertaintyWeight>
                  </logicTreeBranch>
                </logicTreeBranchSet>
              </logicTreeBranchingLevel>
            </logicTree>
        """)
        self.parse_invalid(
            xml, ValueError, "Invalid group name '+100'. Try quoting it.")

    def test_gmpe_uncertainty(self):
        xml = _make_nrml("""\
        <logicTree logicTreeID="lt1">
            <logicTreeBranchingLevel branchingLevelID="bl1">
                <logicTreeBranchSet uncertaintyType="bGRRelative"
                                    branchSetID="bs1"
                                    applyToTectonicRegionType="Shield">
                    <logicTreeBranch branchID="b1">
                        <uncertaintyModel>+1</uncertaintyModel>
                        <uncertaintyWeight>1.0</uncertaintyWeight>
                    </logicTreeBranch>
                </logicTreeBranchSet>
            </logicTreeBranchingLevel>
        </logicTree>""")
        self.parse_invalid(
            xml, gsim_lt.InvalidLogicTree,
            'only uncertainties of type "gmpeModel" are allowed '
            'in gmpe logic tree')

    def test_two_branchsets_in_one_level(self):
        xml = _make_nrml("""\
        <logicTree logicTreeID="lt1">
            <logicTreeBranchingLevel branchingLevelID="bl1">
                <logicTreeBranchSet uncertaintyType="gmpeModel"
                                    branchSetID="bs1"
                                    applyToTectonicRegionType="Volcanic">
                    <logicTreeBranch branchID="b1">
                        <uncertaintyModel>
                            SadighEtAl1997
                        </uncertaintyModel>
                        <uncertaintyWeight>1.0</uncertaintyWeight>
                    </logicTreeBranch>
                </logicTreeBranchSet>
                <logicTreeBranchSet uncertaintyType="gmpeModel"
                            branchSetID="bs2"
                            applyToTectonicRegionType="Subduction IntraSlab">
                    <logicTreeBranch branchID="b2">
                        <uncertaintyModel>
                            SadighEtAl1997
                        </uncertaintyModel>
                        <uncertaintyWeight>1.0</uncertaintyWeight>
                    </logicTreeBranch>
                </logicTreeBranchSet>
            </logicTreeBranchingLevel>
        </logicTree>
        """)
        self.parse_invalid(
            xml, gsim_lt.InvalidLogicTree,
            'Branching level bl1 has multiple branchsets')

    def test_branchset_id_not_unique(self):
        xml = _make_nrml("""\
            <logicTree logicTreeID="lt1">
              <logicTreeBranchingLevel branchingLevelID="bl1">
                <logicTreeBranchSet uncertaintyType="gmpeModel"
                                    branchSetID="bs1"
                  applyToTectonicRegionType="Shield">
                  <logicTreeBranch branchID="b1">
                    <uncertaintyModel>ChiouYoungs2008</uncertaintyModel>
                    <uncertaintyWeight>0.7</uncertaintyWeight>
                  </logicTreeBranch>
                  <logicTreeBranch branchID="b2">
                    <uncertaintyModel>SadighEtAl1997</uncertaintyModel>
                    <uncertaintyWeight>0.3</uncertaintyWeight>
                  </logicTreeBranch>
                </logicTreeBranchSet>
              </logicTreeBranchingLevel>
              <logicTreeBranchingLevel branchingLevelID="bl2">
                <logicTreeBranchSet uncertaintyType="gmpeModel"
                                    branchSetID="bs1"
                  applyToTectonicRegionType="Subduction Interface">
                  <logicTreeBranch branchID="b3">
                    <uncertaintyModel>ChiouYoungs2008</uncertaintyModel>
                    <uncertaintyWeight>0.6</uncertaintyWeight>
                  </logicTreeBranch>
                  <logicTreeBranch branchID="b4">
                    <uncertaintyModel>SadighEtAl1997</uncertaintyModel>
                    <uncertaintyWeight>0.4</uncertaintyWeight>
                  </logicTreeBranch>
                </logicTreeBranchSet>
              </logicTreeBranchingLevel>
            </logicTree>
        """)
        self.parse_invalid(
            xml, gsim_lt.InvalidLogicTree,
            "Duplicated branchSetID bs1")

    def test_invalid_gsim(self):
        xml = _make_nrml("""\
        <logicTree logicTreeID="lt1">
            <logicTreeBranchingLevel branchingLevelID="bl1">
                <logicTreeBranchSet uncertaintyType="gmpeModel"
                            branchSetID="bs1"
                            applyToTectonicRegionType="Shield">
                    <logicTreeBranch branchID="b1">
                        <uncertaintyModel>
                            SAdighEtAl1997
                        </uncertaintyModel>
                        <uncertaintyWeight>1.0</uncertaintyWeight>
                    </logicTreeBranch>
                </logicTreeBranchSet>
            </logicTreeBranchingLevel>
        </logicTree>
        """)
        self.parse_invalid(
            xml, ValueError, "Unknown GSIM: SAdighEtAl1997")

    def test_tectonic_region_type_used_twice(self):
        xml = _make_nrml("""\
        <logicTree logicTreeID="lt1">
            <logicTreeBranchingLevel branchingLevelID="bl1">
                <logicTreeBranchSet uncertaintyType="gmpeModel"
                            branchSetID="bs1"
                            applyToTectonicRegionType="Subduction Interface">
                    <logicTreeBranch branchID="b1">
                        <uncertaintyModel>
                            SadighEtAl1997
                        </uncertaintyModel>
                        <uncertaintyWeight>1.0</uncertaintyWeight>
                    </logicTreeBranch>
                </logicTreeBranchSet>
            </logicTreeBranchingLevel>
            <logicTreeBranchingLevel branchingLevelID="bl2">
                <logicTreeBranchSet uncertaintyType="gmpeModel"
                            branchSetID="bs2"
                            applyToTectonicRegionType="Subduction Interface">
                    <logicTreeBranch branchID="b2">
                        <uncertaintyModel>
                            ChiouYoungs2008
                        </uncertaintyModel>
                        <uncertaintyWeight>1.0</uncertaintyWeight>
                    </logicTreeBranch>
                </logicTreeBranchSet>
            </logicTreeBranchingLevel>
        </logicTree>
        """)
        self.parse_invalid(
            xml, gsim_lt.InvalidLogicTree,
            "Found duplicated applyToTectonicRegionType="
            "['Subduction Interface', 'Subduction Interface']")

    def test_SHARE(self):
        # this is actually a reduced version of the full SHARE logic tree
        xml = codecs.open(
            os.path.join(DATADIR, 'gmpe_logic_tree_share_reduced.xml'),
            encoding='utf8').read().encode('utf8')
        as_model_trts = ['Active Shallow Crust', 'Stable Shallow Crust',
                         'Shield', 'Volcanic']
        fs_bg_model_trts = ['Active Shallow Crust', 'Stable Shallow Crust']
        as_model_lt = self.parse_valid(xml, as_model_trts)
        fs_bg_model_lt = self.parse_valid(xml, fs_bg_model_trts)
        self.assertEqual(as_model_lt.get_num_branches(),
                         {'Active Shallow Crust': 4,
                          'Shield': 2,
                          'Stable Shallow Crust': 5,
                          'Volcanic': 1})
        self.assertEqual(fs_bg_model_lt.get_num_branches(),
                         {'Active Shallow Crust': 4,
                          'Stable Shallow Crust': 5})
        self.assertEqual(as_model_lt.get_num_paths(), 40)
        self.assertEqual(fs_bg_model_lt.get_num_paths(), 20)
        self.assertEqual(len(as_model_lt.get_realizations()), 5 * 4 * 2 * 1)
        effective_rlzs = set(
            rlz.pid for rlz in fs_bg_model_lt.get_realizations())
        self.assertEqual(len(effective_rlzs), 5 * 4)

    def test_sampling(self):
        xml = _make_nrml("""\
        <logicTree logicTreeID="lt1">
            <logicTreeBranchingLevel branchingLevelID="bl1">
                <logicTreeBranchSet uncertaintyType="gmpeModel"
                                    branchSetID="bs1"
                                    applyToTectonicRegionType="Volcanic">
                    <logicTreeBranch branchID="b1">
                        <uncertaintyModel>
                            SadighEtAl1997
                        </uncertaintyModel>
                        <uncertaintyWeight>0.4</uncertaintyWeight>
                    </logicTreeBranch>
                    <logicTreeBranch branchID="b2">
                        <uncertaintyModel>
                            ToroEtAl2002
                        </uncertaintyModel>
                        <uncertaintyWeight>0.6</uncertaintyWeight>
                    </logicTreeBranch>
                </logicTreeBranchSet>
            </logicTreeBranchingLevel>
        </logicTree>
        """)
        # test a large number of samples with the algorithm used in the engine
        counter = collections.Counter()
        gsim_rlzs = self.parse_valid(xml, ["Volcanic"]).get_realizations()
        probs = lt.random(1000, 42, 'early_weights')
        rlzs = lt.sample(gsim_rlzs, probs, 'early_weights')
        for rlz in rlzs:
            counter[rlz.lt_path] += 1
        # the percentages will be close to 40% and 60%
        self.assertEqual(counter, {('gA0',): 402, ('gB0',): 598})

    def test_multiple(self):
        xml = _make_nrml("""\
        <logicTree logicTreeID="EUR">
                <logicTreeBranchSet uncertaintyType="gmpeModel"
                                    branchSetID="bs1"
                                    applyToTectonicRegionType="Volcanic">
                    <logicTreeBranch branchID="b1">
                        <uncertaintyModel>
                            SadighEtAl1997
                        </uncertaintyModel>
                        <uncertaintyWeight>0.4</uncertaintyWeight>
                    </logicTreeBranch>
                    <logicTreeBranch branchID="b2">
                        <uncertaintyModel>
                            ToroEtAl2002
                        </uncertaintyModel>
                        <uncertaintyWeight>0.6</uncertaintyWeight>
                    </logicTreeBranch>
                </logicTreeBranchSet>
        </logicTree>
        <logicTree logicTreeID="MIE">
                <logicTreeBranchSet uncertaintyType="gmpeModel"
                                    branchSetID="bs1"
                                    applyToTectonicRegionType="ASC">
                    <logicTreeBranch branchID="b1">
                        <uncertaintyModel>
                            SadighEtAl1997
                        </uncertaintyModel>
                        <uncertaintyWeight>1</uncertaintyWeight>
                    </logicTreeBranch>
                </logicTreeBranchSet>
        </logicTree>
        """)
        lts = logictree.GsimLogicTree.read_dict(gettemp(xml))
        self.assertEqual(list(lts), ['EUR', 'MIE'])


class LogicTreeProcessorTestCase(unittest.TestCase):
    def setUp(self):
        # this is an example with number_of_logic_tree_samples = 1
        oqparam = tests.get_oqparam('classical_job.ini')
        self.source_model_lt = readinput.get_source_model_lt(oqparam)
        self.gmpe_lt = readinput.get_gsim_lt(
            oqparam, ['Active Shallow Crust', 'Subduction Interface'])
        self.seed = oqparam.random_seed

    def test_sample_source_model(self):
        [rlz] = self.source_model_lt.get_realizations()
        self.assertEqual(rlz.value, ['example-source-model.xml', 0.0, 0.1])
        self.assertEqual(('b1', 'b4', 'b6'), rlz.lt_path)

    def test_sample_gmpe(self):
        probs = lt.random(1, self.seed, 'early_weights')
        [rlz] = lt.sample(
            self.gmpe_lt.get_realizations(), probs, 'early_weights')
        gsims = (valid.gsim('ChiouYoungs2008'), valid.gsim('SadighEtAl1997'))
        self.assertEqual(rlz.value, gsims)
        self.assertEqual(rlz.weight[-1], 0.5)
        self.assertEqual(('gB0', 'gA1'), rlz.lt_path)


class LogicTreeProcessorParsePathTestCase(unittest.TestCase):
    def setUp(self):
        oqparam = tests.get_oqparam('classical_job.ini')
        self.source_model_lt = readinput.get_source_model_lt(oqparam)
        self.gmpe_lt = readinput.get_gsim_lt(
            oqparam, ['Active Shallow Crust', 'Subduction Interface'])

    def test_parse_invalid_smlt(self):
        smlt = os.path.join(DATADIR, 'source_model_logic_tree.xml')
        with self.assertRaises(Exception) as ctx:
            logictree.collect_info(smlt)
        exc = ctx.exception
        self.assertIn('not well-formed (invalid token)', str(exc))
        self.assertEqual(exc.lineno, 5)
        self.assertEqual(exc.offset, 61)
        self.assertEqual(exc.filename, smlt)


class LogicTreeSourceSpecificUncertaintyTest(unittest.TestCase):
    """
    Test the applications of a source-specific uncertainty
    """
    value = {'b1_b21': 1, 'b1_b22': 1, 'b1_b23': 1,
             'b1_b24': 1, 'b1_b25': 1, 'b1_b26': 1,
             'b2_.': 1.2, 'b3_.': 1.3}

    def mean(self, rlzs):
        R = len(rlzs)
        paths = ['_'.join(rlz.sm_lt_path) for rlz in rlzs]
        return sum(self.value[path] * rlz.weight[-1]
                   for rlz, path in zip(rlzs, paths)) / R

    def test_full_path(self):
        path = os.path.join(DATADIR, 'source_specific_uncertainty')
        fname_ini = os.path.join(path, 'job.ini')

        oqparam = readinput.get_oqparam(fname_ini)
        full_lt = readinput.get_full_lt(oqparam)

        mags = [5.7, 5.98, 6.26, 6.54, 6.82, 7.1]
        csm = get_csm(oqparam, full_lt)
        for src in csm.src_groups[0][0]:
            if src.source_id == 'a2':
                self.assertEqual(src.mfd.max_mag, 6.5)
            elif src.source_id == 'a1':
                msg = "Wrong mmax value assigned to source 'a1'"
                self.assertIn(src.mfd.max_mag, mags, msg)

        rlzs = full_lt.get_realizations()  # 6+2 = 8 realizations
        paths = ['b1_b21', 'b1_b22', 'b1_b23', 'b1_b24', 'b1_b25', 'b1_b26',
                 'b2_.', 'b3_.']
        self.assertEqual(['_'.join(rlz.sm_lt_path) for rlz in rlzs], paths)
        weights = [0.064988,  # b1_b21
                   0.14077,   # b1_b22
                   0.185878,  # b1_b23
                   0.163723,  # b1_b24
                   0.100569,  # b1_b25
                   0.044072,  # b1_b26
                   0.2,       # b2_.
                   0.1]       # b3_.
        # b1_b21 has weight 0.7 * 0.09284 = 0.064988
        numpy.testing.assert_almost_equal(
            weights, [rlz.weight[-1] for rlz in rlzs])

        numpy.testing.assert_almost_equal(self.mean(rlzs), 0.13375)

    def test_sampling_early_weights(self):
        fname_ini = os.path.join(
            os.path.join(DATADIR, 'source_specific_uncertainty'), 'job.ini')
        oqparam = readinput.get_oqparam(fname_ini)
        oqparam.number_of_logic_tree_samples = 10
        oqparam.sampling_method = 'early_weights'
        full_lt = readinput.get_full_lt(oqparam)
        rlzs = full_lt.get_realizations()  # 10 realizations
        paths = ['b1_b22', 'b1_b22', 'b1_b23', 'b1_b23', 'b1_b23', 'b1_b24',
                 'b1_b24', 'b1_b24', 'b1_b25', 'b2_.']
        self.assertEqual(['_'.join(rlz.sm_lt_path) for rlz in rlzs], paths)

        # the weights are all equal
        weights = [0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1]
        numpy.testing.assert_almost_equal(
            weights, [rlz.weight[-1] for rlz in rlzs])
        numpy.testing.assert_almost_equal(self.mean(rlzs), 0.102)

    def test_sampling_late_weights(self):
        fname_ini = os.path.join(
            os.path.join(DATADIR, 'source_specific_uncertainty'), 'job.ini')
        oqparam = readinput.get_oqparam(fname_ini)
        oqparam.number_of_logic_tree_samples = 10
        oqparam.sampling_method = 'late_weights'
        full_lt = readinput.get_full_lt(oqparam)
        rlzs = full_lt.get_realizations()  # 10 realizations
        paths = ['b1_b21', 'b1_b22', 'b1_b23', 'b1_b23',
                 'b2_.', 'b2_.', 'b2_.', 'b2_.', 'b3_.', 'b3_.']
        self.assertEqual(['_'.join(rlz.sm_lt_path) for rlz in rlzs], paths)
        # The three root branches are sampled uniformly. The b1 subtree
        # has six children, giving q=1/18 there and q=1/3 for b2 and b3.
        # Repeated samples retain individual p/q weights after expansion.
        weights = numpy.array([.064988 * 18, .14077 * 18,
                               .185878 * 18, .185878 * 18] +
                              [.2 * 3] * 4 + [.1 * 3] * 2)
        weights /= weights.sum()
        numpy.testing.assert_almost_equal(
            weights, [rlz.weight[-1] for rlz in rlzs])
        expected = numpy.dot(weights, [1.] * 4 + [1.2] * 4 + [1.3] * 2) / 10
        numpy.testing.assert_almost_equal(self.mean(rlzs), expected)

    def test_late_sampling_matches_enumeration(self):
        fname_ini = os.path.join(
            DATADIR, 'source_specific_uncertainty', 'job.ini')
        full_lt = readinput.get_full_lt(readinput.get_oqparam(fname_ini))
        exact = sum(self.value['_'.join(r.sm_lt_path)] * r.weight[-1]
                    for r in full_lt.get_realizations())
        for method in ('late_weights', 'late_latin'):
            with self.subTest(method=method):
                rlzs = full_lt.sample(10000, 42, method)
                mean = sum(self.value['_'.join(r.sm_lt_path)] * r.weight[-1]
                           for r in rlzs)
                self.assertAlmostEqual(mean, exact, delta=.005)

    def test_smlt_bad(self):
        # apply to a source that does not exist in the given branch
        path = os.path.join(DATADIR, 'source_specific_uncertainty')
        job_ini = os.path.join(path, 'job.ini')
        oqparam = readinput.get_oqparam(job_ini)
        oqparam.inputs['source_model_logic_tree'] = os.path.join(
            oqparam.base_path, 'smlt_bad.xml')
        with self.assertRaises(ValueError) as ctx:
            readinput.get_composite_source_model(oqparam)
        self.assertIn('The source c1 is not in the source model, please fix '
                      'applyToSources', str(ctx.exception))


sm_xml = '''\
<?xml version='1.0' encoding='utf-8'?>
<nrml xmlns:gml="http://www.opengis.net/gml"
      xmlns="http://openquake.org/xmlns/nrml/0.4">
    <sourceModel name="">
        <areaSource id="1" name="A" tectonicRegion="Active Shallow Crust">
            <areaGeometry>
                <gml:Polygon>
                    <gml:exterior>
                        <gml:LinearRing>
                            <gml:posList>
                             -0.5 -0.5 -0.5  0.0 0.0  0.0 0.0 -0.5
                            </gml:posList>
                        </gml:LinearRing>
                    </gml:exterior>
                </gml:Polygon>
                <upperSeismoDepth>0.0</upperSeismoDepth>
                <lowerSeismoDepth>10.0</lowerSeismoDepth>
            </areaGeometry>
            <magScaleRel>WC1994</magScaleRel>
            <ruptAspectRatio>1.0</ruptAspectRatio>
            <truncGutenbergRichterMFD aValue="2.0" bValue="1.0"
                                      minMag="5.0" maxMag="6.5" />
            <nodalPlaneDist>
                <nodalPlane probability="1.0"
                            strike="0.0" dip="90.0" rake="0.0" />
            </nodalPlaneDist>
            <hypoDepthDist>
                <hypoDepth probability="1." depth="5.0" />
            </hypoDepthDist>
        </areaSource>
    </sourceModel>
</nrml>'''

lt_xml = '''\
<?xml version="1.0" encoding="UTF-8"?>
<nrml xmlns:gml="http://www.opengis.net/gml"
      xmlns="http://openquake.org/xmlns/nrml/0.4">
    <logicTree logicTreeID="lt1">
            <logicTreeBranchSet uncertaintyType="sourceModel"
                                branchSetID="bs1">
                <logicTreeBranch branchID="b11">
                    <uncertaintyModel>source_model.xml</uncertaintyModel>
                    <uncertaintyWeight>1.0</uncertaintyWeight>
                </logicTreeBranch>
            </logicTreeBranchSet>

            <logicTreeBranchSet uncertaintyType="abGRAbsolute"
                                applyToSources="1" branchSetID="bs21">
                <logicTreeBranch branchID="b21">
                    <uncertaintyModel>2.2 1.2</uncertaintyModel>
                    <uncertaintyWeight>0.1</uncertaintyWeight>
                </logicTreeBranch>
                <logicTreeBranch branchID="b22">
                    <uncertaintyModel>2.1 1.1</uncertaintyModel>
                    <uncertaintyWeight>0.9</uncertaintyWeight>
                </logicTreeBranch>
            </logicTreeBranchSet>

            <logicTreeBranchSet uncertaintyType="maxMagGRAbsolute"
                                applyToSources="1" branchSetID="bs31">
                <logicTreeBranch branchID="b31">
                    <uncertaintyModel>6.3</uncertaintyModel>
                    <uncertaintyWeight>0.4</uncertaintyWeight>
                </logicTreeBranch>
                <logicTreeBranch branchID="b32">
                    <uncertaintyModel>6.5</uncertaintyModel>
                    <uncertaintyWeight>0.6</uncertaintyWeight>
                </logicTreeBranch>
            </logicTreeBranchSet>
    </logicTree>
</nrml>
'''

class SerializeSmltTestCase(unittest.TestCase):
    def test(self):
        smlta = _TestableSourceModelLogicTree(
            'lt', {'lt': lt_xml, 'source_model.xml': sm_xml})
        with hdf5.File.temporary() as h5:
            h5['smlt'] = smlta
        with hdf5.File(h5.path) as h5:  # deserialize
            smltb = h5['smlt']
        # check the deserialized SMLT is equal to the original one
        for brid in ['b11', 'b21', 'b31']:
            ba = smlta.branches[brid]
            bb = smltb.branches[brid]
            self.assertEqual(repr(ba), repr(bb))


class ReduceSmltTestCase(unittest.TestCase):
    """
    Reduction of a source model logic tree to a single source
    """
    # the branchset sm2 has 4 branches (b02, b03, b04, b05) and there are
    # two "child" branchsets, each one applied to a pair of branches; this
    # is the structure of the ssmLT of the Taiwan model, see the sources
    # NP2, NP3, NP4, NP5 in the file TEM/in/ssmLT.xml
    smlt = """\
    <logicTree logicTreeID="lt1">
        <logicTreeBranchSet uncertaintyType="sourceModel"
                            branchSetID="sm1">
            <logicTreeBranch branchID="b01">
                <uncertaintyModel>area.xml</uncertaintyModel>
                <uncertaintyWeight>1.0</uncertaintyWeight>
            </logicTreeBranch>
        </logicTreeBranchSet>
        <logicTreeBranchSet uncertaintyType="extendModel"
                            branchSetID="sm2">
            <logicTreeBranch branchID="b02">
                <uncertaintyModel>fault1.xml</uncertaintyModel>
                <uncertaintyWeight>0.1</uncertaintyWeight>
            </logicTreeBranch>
            <logicTreeBranch branchID="b03">
                <uncertaintyModel>fault2.xml</uncertaintyModel>
                <uncertaintyWeight>0.2</uncertaintyWeight>
            </logicTreeBranch>
            <logicTreeBranch branchID="b04">
                <uncertaintyModel>fault3.xml</uncertaintyModel>
                <uncertaintyWeight>0.3</uncertaintyWeight>
            </logicTreeBranch>
            <logicTreeBranch branchID="b05">
                <uncertaintyModel>fault4.xml</uncertaintyModel>
                <uncertaintyWeight>0.4</uncertaintyWeight>
            </logicTreeBranch>
        </logicTreeBranchSet>
        <logicTreeBranchSet uncertaintyType="extendModel"
                            applyToBranches="b02 b04" branchSetID="ex1">
            <logicTreeBranch branchID="e1_1">
                <uncertaintyModel>extra1.xml</uncertaintyModel>
                <uncertaintyWeight>0.5</uncertaintyWeight>
            </logicTreeBranch>
            <logicTreeBranch branchID="e1_2">
                <uncertaintyModel>extra2.xml</uncertaintyModel>
                <uncertaintyWeight>0.5</uncertaintyWeight>
            </logicTreeBranch>
        </logicTreeBranchSet>
        <logicTreeBranchSet uncertaintyType="extendModel"
                            applyToBranches="b03 b05" branchSetID="ex2">
            <logicTreeBranch branchID="e2_1">
                <uncertaintyModel>extra3.xml</uncertaintyModel>
                <uncertaintyWeight>0.5</uncertaintyWeight>
            </logicTreeBranch>
            <logicTreeBranch branchID="e2_2">
                <uncertaintyModel>extra4.xml</uncertaintyModel>
                <uncertaintyWeight>0.5</uncertaintyWeight>
            </logicTreeBranch>
        </logicTreeBranchSet>
    </logicTree>"""

    def setUp(self):
        # the source is in the first branchset only, so reducing to it
        # removes all the branches of the second branchset
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for fname, src_id in zip(
                ['area.xml', 'fault1.xml', 'fault2.xml', 'fault3.xml',
                 'fault4.xml', 'extra1.xml', 'extra2.xml', 'extra3.xml',
                 'extra4.xml'],
                ['area', 'f1', 'f2', 'f3', 'f4', 'x1', 'x2', 'x3', 'x4']):
            with open(os.path.join(self.tmp.name, fname), 'w') as f:
                f.write(_point_source_model(src_id))
        with open(os.path.join(self.tmp.name, 'ssmLT.xml'), 'w') as f:
            f.write(_make_nrml(self.smlt))
        self.smlt_path = os.path.join(self.tmp.name, 'ssmLT.xml')

    def test_full_enumeration(self):
        # 4 branches in sm2, each one with 2 branches in ex1 or ex2
        smlt = logictree.SourceModelLogicTree(self.smlt_path)
        self.assertEqual(smlt.num_paths, 8)

    def test_reduce_to_branch(self):
        # the source 'f2' is in the branch b03, so only ex2 applies; the
        # collapsed branches b02, b04, b05 (weight .8) are still there
        smlt = logictree.SourceModelLogicTree(self.smlt_path)
        red = smlt.reduce('f2', num_samples=0)
        self.assertEqual(red.num_paths, 2)
        [rlz] = [r for r in red.get_realizations() if r.lt_path[1] == 'b03']
        self.assertEqual(rlz.lt_path, ('b01', 'b03', 'e2_2'))
        self.assertEqual(rlz.value, ['', 'fault2.xml', ''])
        self.assertEqual(rlz.weight, .2)

    def test_reduce_removed_branches(self):
        # reducing to 'area', contained in b01, removes the branches
        # b02, b03, b04, b05, which are collapsed into a branch with ID
        # b05; both ex1 and ex2 are applied to branches that do not exist
        # anymore, so the reduced logic tree has a single path and must
        # not raise "branch 'b05' already has child branchset"
        smlt = logictree.SourceModelLogicTree(self.smlt_path)
        red = smlt.reduce('area', num_samples=0)
        self.assertEqual(red.num_paths, 1)
        [rlz] = red.get_realizations()
        self.assertEqual(rlz.value, ['area.xml', '', ''])
        self.assertEqual(rlz.weight, 1.0)

    def test_reduce_ignores_unapplicable_uncertainties(self):
        # ex1 is applied to b02, b04, which do not define f2, so the
        # branchset is replaced by a single empty branch; the source model
        # file is the only one defining f2
        smlt = logictree.SourceModelLogicTree(self.smlt_path)
        red = smlt.reduce('f2', num_samples=0)
        [bset] = [b for b in red.branchsets if b.id == 'ex1']
        [br] = bset.branches
        self.assertEqual((br.branch_id, br.value, br.weight), ('e1_2', '', 1.))
        self.assertEqual([os.path.basename(p) for p in red.info.smpaths],
                         ['fault2.xml'])

    def test_reduce_with_branch_id(self):
        # the branch can be specified explicitly, i.e. reduce to f2 in b03
        smlt = logictree.SourceModelLogicTree(self.smlt_path)
        red = smlt.reduce('f2!b03', num_samples=0)
        self.assertEqual(red.num_paths, 2)
        self.assertEqual(
            [rlz.value[1] for rlz in red.get_realizations()],
            ['fault2.xml', ''])

    def test_reduce_requires_the_exact_id(self):
        # reducing to a prefix of the source IDs is an error
        smlt = logictree.SourceModelLogicTree(self.smlt_path)
        with self.assertRaises(NameError):
            smlt.reduce('f')


class ReduceLtTestCase(unittest.TestCase):
    def test(self):
        raise unittest.SkipTest('Not used')
        ssmLT = os.path.join(DATADIR, 'ssmLT.xml')
        gmmLT = os.path.join(DATADIR, 'gmmLT.xml')
        smlt = logictree.SourceModelLogicTree(ssmLT, test_mode=True)
        gslt = logictree.GsimLogicTree(gmmLT)
        paths = '''\
[ABCDEF]~[AB][DEF][GHI][JKL][M][PQR][ST]
[ABCDEF]~[C][DEF][GHI][JKL][O][PQR][U]
[ABCDEF]~[B][DEF][GHI][JKL][O][PQR][ST]
[ABCDEF]~[AB][DEF][GHI][JKL][N][PQR][ST]
[ABCDEF]~[C][DEF][GHI][JKL][M][PQR][U]
[ABCDEF]~[C][DEF][GHI][JKL][M][PQR][ST]
[ABCDEF]~[AB][DEF][GHI][JKL][O][PQR][U]
[ABCDEF]~[ABC][DEF][GHI][JKL][N][PQR][U]
[ABCDEF]~[AB][DEF][GHI][JKL][M][PQR][U]
[ABCDEF]~[A][DEF][GHI][JKL][O][PQR][ST]
[ABCDEF]~[C][DEF][GHI][JKL][O][PQR][ST]
[ABCDEF]~[C][DEF][GHI][JKL][N][PQR][ST]'''.split()
        full_lt = unittest.mock.Mock(source_model_lt=smlt, gsim_lt=gslt)
        dic = logictree.reduce_full(full_lt, paths)
        pprint.pprint(dic)


class TaxonomyMappingTestCase(unittest.TestCase):
    taxidx = {'taxo1': 1, 'taxo2': 2, 'taxo3': 3, 'taxo4': 4}

    def test_missing_taxo(self):
        xml = '''taxonomy,conversion,weight
taxo1,taxo1,1
taxo2,taxo2,1
taxo3,taxo3,1
'''
        with self.assertRaises(openquake.hazardlib.InvalidFile) as ctx:
            inp = dict(taxonomy_mapping=gettemp(xml))
            oq = unittest.mock.Mock(inputs=inp, loss_types=['structural'],
                                    impact=False)
            readinput.taxonomy_mapping(oq, self.taxidx)
        self.assertIn("{'taxo4'} are in the exposure but not in",
                      str(ctx.exception))

    def test_wrong_weight(self):
        xml = '''taxonomy,conversion,weight
taxo1,taxo1,1
taxo2,taxo2,1
taxo3,taxo3,1
taxo4,taxo1,.5
taxo4,taxo2,.4
'''
        with self.assertRaises(openquake.hazardlib.InvalidFile) as ctx:
            inp = dict(taxonomy_mapping=gettemp(xml))
            oq = unittest.mock.Mock(inputs=inp, loss_types=['structural'],
                                    impact=False)
            readinput.taxonomy_mapping(oq, self.taxidx)
        self.assertIn("the weights do not sum up to 1 for taxo4",
                      str(ctx.exception))

    def test_mixed_lines(self):
        xml = '''taxonomy,conversion,weight
taxo1,taxo1,1
taxo2,taxo2,1
taxo4,taxo2,.5
taxo3,taxo3,1
taxo4,taxo1,.5
'''
        inp = dict(taxonomy_mapping=gettemp(xml))
        oq = unittest.mock.Mock(inputs=inp, loss_types=['structural'],
                                impact=False)
        got = readinput.taxonomy_mapping(oq, self.taxidx)
        exp = pandas.DataFrame(
            dict(risk_id='taxo1 taxo2 taxo2 taxo3 taxo1'.split(),
                 weight=[1., 1., .5, 1., .5],
                 peril=['*'] * 5,
                 country=['?'] * 5,
                 taxi=[1, 2, 4, 3, 4]))
        pandas.testing.assert_frame_equal(got, exp)


def _full_lt(num_samples=0, seed=42, sampling_method='early_weights'):
    # a full logic tree of the classical case_05 (6 source models, 12 GMPEs)
    dname = os.path.dirname(case_05.__file__)
    smlt = logictree.SourceModelLogicTree(
        os.path.join(dname, 'smlt.xml'), seed=seed, num_samples=num_samples,
        sampling_method=sampling_method)
    gslt = logictree.GsimLogicTree(
        os.path.join(dname, 'gmpe_logic_tree_MPS19.xml'),
        ['Active Shallow Crust'])
    return logictree.FullLogicTree(smlt, gslt)


def _keys(rlzs):
    # what identifies a realization: source model path, ordinal, weight,
    # GMPEs
    return [(tuple(rlz.sm_lt_path), rlz.ordinal,
             round(float(rlz.weight[0]), 12),
             tuple(str(v) for v in rlz.gsim_rlz.value))
            for rlz in rlzs]


class FullLogicTreeSampleTestCase(unittest.TestCase):
    def test_sample(self):
        # sample(n, seed) gives the realizations of a tree with
        # number_of_logic_tree_samples=n and the same seed
        flt = _full_lt()
        before = _keys(flt.get_realizations())
        got = flt.sample(7, 42)
        expected = _full_lt(num_samples=7, seed=42).get_realizations()
        self.assertEqual(len(got), 7)
        self.assertEqual(_keys(got), _keys(expected))
        # the tree is not modified
        self.assertEqual(flt.source_model_lt.num_samples, 0)
        self.assertEqual(_keys(flt.get_realizations()), before)

    def test_sample_methods(self):
        flt = _full_lt()
        early = _keys(flt.sample(7, 42))
        late = _keys(flt.sample(7, 42, 'late_weights'))
        self.assertNotEqual(early, late)
        self.assertEqual(early, _keys(flt.sample(7, 42)))  # deterministic

    def test_sample_rejects_zero(self):
        with self.assertRaises(ValueError):
            _full_lt().sample(0, 42)


def teardown_module():
    parallel.Starmap.shutdown()
