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
"""Store exposure aggregates and secondary-peril summaries."""
import logging

import numpy

from openquake.baselib import hdf5


def create_exposure_by_lse(dstore):
    oq = dstore['oqparam']
    peril_imt2name = {
        'AllstadtEtAl2022Landslides_LSE': 'landslide',
        'AllstadtEtAl2022Liquefaction_LSE': 'liquefaction',
    }
    if not any(imt in oq.sec_imts for imt in peril_imt2name):
        return
    avg_gmf_array = dstore['avg_gmf'][:]
    assetcol = dstore['assetcol']
    if 'exposure' in oq.inputs:
        exposure_hdf5 = oq.inputs['exposure'][0]
    else:
        exposure_hdf5 = None
    for sec_imt in oq.sec_imts:
        if sec_imt not in peril_imt2name:
            continue
        secondary_peril = peril_imt2name[sec_imt]
        df = assetcol.aggregate_exposure_by_lse_tier(
            oq.aggregate_by, avg_gmf_array, oq.all_imts(), secondary_peril,
            exposure_hdf5=exposure_hdf5)
        dstore.create_df(f'exposure_by_{secondary_peril}_lse', df)


def save_agg_values(dstore, assetcol, lossnames, aggby):
    """
    Store agg_keys, agg_values.
    :returns: the aggkey dictionary key -> tags
    """
    if aggby:
        aggids, aggtags = assetcol.build_aggids(aggby)
        logging.info('Storing %d aggregation keys', len(aggids))
        agg_keys = ['\t'.join(tags) for tags in aggtags]
        dstore['agg_keys'] = numpy.array(agg_keys, hdf5.vstr)
        if 'assetcol' not in set(dstore):
            dstore['assetcol'] = assetcol
    if assetcol.get_value_fields():
        dstore['agg_values'] = assetcol.get_agg_values(aggby)
