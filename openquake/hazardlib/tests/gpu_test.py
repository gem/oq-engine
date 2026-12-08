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
# along with OpenQuake. If not, see <http://www.gnu.org/licenses/>.
import os
import unittest
from unittest import mock
import numpy
from openquake.baselib.general import DictArray
from openquake.hazardlib import gpu, valid
from openquake.hazardlib.calc.filters import IntegrationDistance
from openquake.hazardlib.contexts import ContextMaker
from openquake.hazardlib.geo import Point, NodalPlane
from openquake.hazardlib.mfd import TruncatedGRMFD
from openquake.hazardlib.pmf import PMF
from openquake.hazardlib.rmap_maker import RmapMaker
from openquake.hazardlib.scalerel import WC1994
from openquake.hazardlib.site import Site, SiteCollection
from openquake.hazardlib.source import PointSource
from openquake.hazardlib.tom import PoissonTOM

GSIMS = ['[AtkinsonBoore2006Modified2011]',
         '[NRCan15SiteTerm]\ngmpe_name = "PezeshkEtAl2011NEHRPBC"',
         '[SilvaEtAl2002MwNSHMP2008]']


def make_source():
    src = PointSource(
        'src', 'src', 'Stable Shallow Crust',
        TruncatedGRMFD(min_mag=4.5, max_mag=7., bin_width=0.1,
                       a_val=3., b_val=1.),
        2., WC1994(), 1.5, PoissonTOM(1.), 0.1, 30.,
        Point(0., 0., 0.),
        PMF([(.5, NodalPlane(strike, 45, 90)) for strike in (0, 90)]),
        PMF([(1., 10.)]))
    src.grp_id = 0
    src.id = 0
    src.weight = 1.
    return src


def get_rates(env):
    # the rates computed by the RmapMaker with the given environment;
    # 100 sites up to ~170 km from the source, with vs30 from 200 to 900
    lons = numpy.linspace(-1.5, 1.5, 10)
    sites = SiteCollection([
        Site(Point(lon, lat), vs30=200. + 7 * i, vs30measured=True,
             z1pt0=30., z2pt5=1.)
        for i, (lon, lat) in enumerate(
            (lon, lat) for lon in lons for lat in lons)])
    imtls = {imt: list(numpy.logspace(-3, .5, 20))
             for imt in ('PGA', 'SA(0.2)', 'SA(1.0)')}
    param = dict(imtls=DictArray(imtls), truncation_level=5.,
                 maximum_distance=IntegrationDistance.new('300'),
                 investigation_time=1.)
    cmaker = ContextMaker('*', [valid.gsim(g) for g in GSIMS], param)
    with mock.patch.dict(os.environ, env, clear=False):
        return RmapMaker(cmaker, sites, [make_source()]).make()['rmap']


class GpuTestCase(unittest.TestCase):
    # the rates computed on the GPU agree with the ones computed on the CPU
    def test_rates(self):
        with mock.patch.dict(os.environ, {'OQ_GPU': '1'}):
            if gpu.get_gpu_rates() is None:
                raise unittest.SkipTest('no usable GPU')
        cpu = get_rates({'OQ_GPU': ''})
        rmap = get_rates({'OQ_GPU': '1'})
        self.assertNotIn('gpu_acc', vars(rmap))  # detached
        numpy.testing.assert_allclose(rmap.array, cpu.array,
                                      rtol=1E-4, atol=1E-9)
        self.assertGreater(cpu.array.max(), 1E-2)
