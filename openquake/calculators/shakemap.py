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
"""Create and store ground-motion fields from ShakeMaps."""
import logging

import numpy

from openquake.baselib import hdf5
from openquake.hazardlib import logictree
from openquake.hazardlib.correlation_models.base import CorrelationContext
from openquake.hazardlib.shakemap.gmfs import (
    to_gmfs, circulant_embedding_feasible)
from openquake.commonlib import readinput, gmf_io
from openquake.calculators.exposure_agg import (
    create_exposure_by_lse, save_agg_values)

U32 = numpy.uint32


def _save_correlation_info(calc, shakemap, gmf_dict, strategy):
    # record for the outputs page the correlation really used; in all
    # cases the conditional medians and standard deviations of the
    # ShakeMap are preserved, while the dependence is imposed by the
    # models, since the station-conditioned covariance is not available
    calc.datastore['correlation_strategy_used'] = numpy.array(
        [strategy], dtype=hdf5.vstr)
    if gmf_dict.get('spatial_model') is None:
        return
    name = gmf_dict['spatial_model'].__class__.__name__
    model = f'{name}, {strategy}'
    if strategy != calc.oqparam.correlation_strategy:
        model += (f' ({calc.oqparam.correlation_strategy} is not '
                  'applicable to these sites)')
    model += ('; approximation imposing the model on the conditional '
              'ShakeMap medians and standard deviations')
    between_model = gmf_dict.get('between_event_model')
    if 'tau' in shakemap.dtype.names:
        model += ('; between-event terms with the conditional tau, ' + (
            'independent across IMTs' if between_model is None else
            f'correlated across IMTs with '
            f'{between_model.__class__.__name__}'))
    elif between_model is not None:
        # only the total uncertainty is known
        logging.warning('The between-event correlation model is not '
                        'used, since the ShakeMap has no tau')
        model += (f'; {between_model.__class__.__name__} not used, '
                  'the ShakeMap has no between-event uncertainty')
    calc.datastore['correlation_model_used'] = numpy.array(
        [model], dtype=hdf5.vstr)


# After correlation, assign the IDs used by both the stored GMFs and assets.
def _store_shakemap_sites(calc, sites, assetcol):
    dstore = calc.datastore
    calc.sitecol = sites.reindexed()
    dstore['sitecol'] = calc.sitecol
    if assetcol is not None:
        assetcol.remap_sites(sites)
        logging.info('Extracted %d assets', len(assetcol))
        calc.assetcol = dstore['assetcol'] = assetcol
        if 'agg_keys' in dstore.hdf5 or 'agg_values' in dstore.hdf5:
            oq = calc.oqparam
            save_agg_values(dstore, assetcol, oq.loss_types, oq.aggregate_by)
    return calc.sitecol


def store_gmfs(calc, sitecol, shakemap, gmf_dict, assetcol=None):
    """
    Store a ShakeMap array as a gmf_data dataset.

    :param sitecol: selected hazard sites in ShakeMap row order, with the
        complete grid for circulant embedding
    :param assetcol: optional assets to remap to the stored site IDs
    """
    logging.info('Building GMFs')
    oq = calc.oqparam
    if gmf_dict['kind'] == 'Silva&Horspool':
        rupture_dict = oq.rupture_dict or {}
        strategy = oq.correlation_strategy
        if (strategy == 'circulant_embedding' and
                not circulant_embedding_feasible(sitecol)):
            # sparse sites, e.g. a ShakeMap with gaps: use Cholesky instead
            logging.warning(
                'Circulant embedding is not applicable to these sites, '
                'using cholesky_decomposition instead')
            strategy = 'cholesky_decomposition'
        _save_correlation_info(calc, shakemap, gmf_dict, strategy)
        gmf_dict.update(
            correlation_strategy=strategy,
            sites=sitecol,
            context=CorrelationContext(
                mag=rupture_dict.get('mag'),
                rake=rupture_dict.get('rake'),
                trt=oq.tectonic_region_type))
    sec_perils = oq.get_sec_perils()  # FIXME: it should be in calc.sec_perils
    with calc.monitor('building/saving GMFs'):
        vs30 = None  # do not amplify, the ShakeMap takes care of that already
        imts, gmfs = to_gmfs(shakemap, gmf_dict, vs30,
                             oq.truncation_level,
                             oq.number_of_ground_motion_fields,
                             oq.random_seed, oq.imtls)
        sitecol = _store_shakemap_sites(calc, sitecol, assetcol)
        N, E, M = gmfs.shape
        events = gmf_io.store_events(calc.datastore, E)
        oq.hazard_imtls = {str(imt): [0] for imt in imts}
        data = numpy.zeros(E*N, oq.gmf_data_dt())
        field2idx = {name: idx for idx, name in enumerate(data.dtype.names)}
        F = len(field2idx)
        if sec_perils:
            # the mag is needed only to compute the secondary perils
            try:
                mag = oq.rupture_dict['mag']
            except KeyError:
                raise RuntimeError(
                    'TODO: extract the magnitude from the ShakeMap!')
        i = 0
        for ei, event in enumerate(events):
            arr = numpy.zeros((N, F))  # (num_sites, num_fields)
            arr[:, 0] = sitecol.sids
            arr[:, 1] = ei
            for m, imt in enumerate(imts):
                arr[:, field2idx[imt.string]] = gmfs[:, ei, m]
            for sec_peril in sec_perils:
                imt_gmf = [(imt, gmfs[:, ei, m]) for m, imt in enumerate(imts)]
                outs = sec_peril.compute(mag, imt_gmf, sitecol)
                for out, key in zip(outs, sec_peril.outputs):
                    idx = field2idx[f'{sec_peril.__class__.__name__}_{key}']
                    arr[:, idx] = out
            for s in numpy.arange(N, dtype=U32):
                # tuple (sid, eid, PGA, SA(0.3), SA(1.0), SA(3.0), sec_imt, ..)
                data[i] = tuple(arr[s])
                i += 1
        gmf_io.create_gmf_data(
            calc.datastore, imts, oq.sec_imts, data=data,
            N=len(sitecol.complete), R=1)
        create_exposure_by_lse(calc.datastore)
        calc.datastore['full_lt'] = logictree.FullLogicTree.fake()
        calc.datastore['weights'] = numpy.ones(1)


def store_gmfs_from_shakemap(calc, haz_sitecol, assetcol):
    """
    Enabled only if there is a shakemap parameter in the job.ini.
    Download, unzip, parse USGS shakemap files and build a corresponding
    set of GMFs which are then filtered with the hazard site collection
    and stored in the datastore.
    """
    oq = calc.oqparam
    with calc.monitor('getting/reducing shakemap'):
        sitecol, shakemap = readinput.assoc_to_shakemap(oq, haz_sitecol)
    # assemble dictionary to decide on the calculation method for the gmfs
    if 'MMI' in oq.imtls:
        # calculations with MMI should be executed
        if len(oq.imtls) == 1:
            # only MMI intensities
            if (oq.within_event_correlation_model or
                    oq.total_residual_correlation_model):
                logging.warning('Calculations with MMI intensities do not '
                                'support correlation. No correlations '
                                'are applied.')

            gmf_dict = {'kind': 'mmi'}
        else:
            # there are also other intensities than MMI
            raise RuntimeError(
                'There are the following intensities in your model: %s '
                'Models mixing MMI and other intensities are not supported. '
                % ', '.join(oq.imtls))
    else:
        # no MMI intensities, calculation with or without correlation
        if (oq.within_event_correlation_model or
                oq.total_residual_correlation_model):
            # spatial and cross-IMT correlation after Silva and Horspool
            gmf_dict = {'kind': 'Silva&Horspool',
                        'spatial_model':
                        oq.get_within_event_correlation_model(),
                        'cross_imt_model':
                        oq.get_total_residual_correlation_model(),
                        'between_event_model':
                        oq.get_between_event_correlation_model(),
                        'cholesky_limit': oq.cholesky_limit,
                        'region_grid_spacing': oq.region_grid_spacing}
        else:
            # no correlation required, basic calculation is faster
            gmf_dict = {'kind': 'basic'}
    store_gmfs(calc, sitecol, shakemap, gmf_dict, assetcol)
    return calc.sitecol, assetcol
