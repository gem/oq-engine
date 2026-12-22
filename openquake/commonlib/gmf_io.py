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
"""Import ground-motion fields and create their datastore datasets."""
import logging
import os

import numpy
import pandas

from openquake.baselib import general, hdf5
from openquake.hazardlib import logictree, site, stats
from openquake.hazardlib.calc.gmf import GmfComputer
from openquake.hazardlib.countries import mosaic_index
from openquake.hazardlib.source import rupture

F32 = numpy.float32
U32 = numpy.uint32


def longname(name, columns):
    """Add the secondary peril prefix to the name"""
    for col in columns:
        if col.endswith(name):
            return col
            break
    else:
        return name


# NB: changes oq.imtls by side effect!
def import_gmfs_csv(dstore, oqparam, sitecol):
    """
    Import in the datastore a ground motion field CSV file.

    :param dstore: the datastore
    :param oqparam: an OqParam instance
    :param sitecol: the site collection
    :returns: event_ids
    """
    [fname] = oqparam.inputs['gmfs']
    dtdict = {'sid': U32,
              'eid': U32,
              'custom_site_id': (numpy.bytes_, 8),
              None: F32}
    array = hdf5.read_csv(
        fname, dtdict,
        renamedict=dict(site_id='sid', event_id='eid', rlz_id='rlzi')
    ).array
    names = array.dtype.names  # rlz_id, sid, ...
    if names[0] == 'rlzi':  # backward compatibility
        names = names[1:]  # discard the field rlzi
    names = [n for n in names if n != 'custom_site_id']
    # strip prefix `gmv_` from the column name
    imts = [name[4:] if name.startswith('gmv_') else name
            for name in names if name not in ('sid', 'eid')]
    missing = sorted(set(oqparam.imtls) - set(imts))
    if missing:
        raise ValueError('The calculation needs %s which is missing from %s' %
                         (', '.join(missing), fname))
    oqparam.hazard_imtls = {imt: [0] for imt in imts}
    arr = numpy.zeros(len(array), oqparam.gmf_data_dt())
    for name in names:
        lname = longname(name, arr.dtype.names)
        arr[name[4:] if name.startswith('gmv_') else lname] = array[name]

    complete = sitecol.complete
    if 'sid' not in names:
        # there is a custom_site_id instead
        to_sid = dict(zip(complete.custom_site_id, complete.sids))
        arr['sid'] = numpy.fromiter(
            map(to_sid.__getitem__, array['custom_site_id']), U32, len(arr))

    n = len(numpy.unique(arr[['sid', 'eid']]))
    if n != len(array):
        raise ValueError('Duplicated site_id, event_id in %s' % fname)
    eids = numpy.unique(array['eid'])
    if len(eids) and eids[0] != 0:
        raise ValueError('The event_id must start from zero in %s' % fname)
    if len(eids) and eids[-1] != len(eids) - 1:
        raise ValueError('The event IDs must be consecutive in %s' % fname)
    data = arr[numpy.isin(arr['sid'], complete.sids)]
    if not len(data):
        raise ValueError('No GMFs in %s match the site collection' % fname)
    data.sort(order=('eid', 'sid'))
    store_events(dstore, eids)
    logging.info('Storing %d events, all relevant', len(eids))
    create_gmf_data(dstore, oqparam.get_primary_imtls(),
                    oqparam.sec_imts, data=data, N=len(complete))
    return eids


# Older GMF files only stored the event count in the events dataset.
def _gmf_event_counts(fnames):
    num_events = []
    for fname in fnames:
        with hdf5.File(fname, 'r') as f:
            attrs = f['gmf_data'].attrs
            num_events.append(attrs['num_events'] if 'num_events' in attrs
                              else len(f['events']))
    return num_events


def import_sites_hdf5(dstore, fnames):
    """
    Store the sites from one file or a merged grid from several files.
    Return the site ID mappings used when merging GMFs.
    """
    dstore['sitecol'], convs = site.merge_sitecols(fnames)
    return convs


# tested in scenario_test/case_33
def import_ruptures_hdf5(h5, fnames):
    """
    Importing the ruptures and the events
    """
    rups = []
    h5.create_dataset(
        'rupgeoms', (0,), hdf5.vfloat32, maxshape=(None,), chunks=True)
    E = 0
    offset = 0
    for fileno, fname in enumerate(fnames):
        with hdf5.File(fname, 'r') as f:
            oq = f['oqparam']
            if oq.mosaic_model:
                # the model index goes in the high bits, so that the rupture
                # IDs of different models cannot collide
                shift = numpy.int64(mosaic_index(oq.mosaic_model)) << 55
            else:
                shift = offset
            events = f['events'][:]
            events['id'] += E
            events['rup_id'] += shift
            if fileno == 0:  # first time
                h5.create_dataset(
                    'events', (0,), events.dtype, maxshape=(None,), chunks=True,
                    compression='gzip')
            hdf5.extend(h5['events'], events)
            arr = f['rupgeoms'][:]
            h5.save_vlen('rupgeoms', list(arr))
            rup = f['ruptures'][:]
            if oq.mosaic_model:
                # the IDs of a model must fit in the 55 low bits, i.e.
                # the source index in the 25 bits above the 30 bits of
                # the counter within the source
                assert rup['id'].max() < 2**55, rup['id'].max()
                assert rup['source_id'].max() < 2**25, rup['source_id'].max()
            rup['id'] += shift
            rup['geom_id'] += offset
            rup['e0'] += E
            E += len(events)
            offset += len(rup)
            if oq.mosaic_model:
                # keep only the ruptures in the model
                model = oq.mosaic_model.encode('ascii')
                rups.extend(rup[rup['model'] == model])
            else:
                rups.extend(rup)
            if oq.mosaic_model and 'full_lt' in f:
                h5[f'full_lt/{oq.mosaic_model}'] = f['full_lt']
                h5[f'source_info/{oq.mosaic_model}'] = f['source_info'][:]

    ruptures = numpy.array(rups, dtype=rups[0].dtype)
    h5.create_dataset('ruptures', data=ruptures, compression='gzip')

    # sanity check
    logging.info('Checking rupture IDs vs event IDs')
    evs = h5['events'][:]
    for rup in ruptures:
        rup_id = evs[rup['e0']]['rup_id']
        assert rup_id == rup['id'], (rup_id, rup['id'])


# Keep all GMF rows at sites not covered by any earlier input file.
def _import_gmf_rows(dstore, fname, conv, covered, event_offset,
                     num_events):
    logging.warning('Importing %s', fname)
    site_ids = pandas.Series(conv, dtype=numpy.int64)
    present = numpy.zeros_like(covered)
    with hdf5.File(fname, 'r') as f:
        imts = f['gmf_data'].attrs['imts'].split()
        size = len(f['gmf_data/sid'])
        logging.info('Reading %s rows from %s', format(size, '_'), fname)
        # Relevant-GMF exports preserve original IDs but count only
        # the exported events. Fit those IDs into this file's event range.
        eids = f['gmf_data/eid']
        sparse_ids = None
        if any((eids[slc] >= num_events).any() for slc in
               general.gen_slices(0, size, 10_000_000)):
            sparse_ids = numpy.unique(eids[:])
            if len(sparse_ids) > num_events:
                raise ValueError(f'{fname}: more GMF event IDs than events')
        for slc in general.gen_slices(0, size, 10_000_000):
            df = f.read_df('gmf_data', slc=slc)
            sids = df.sid.map(site_ids).to_numpy(numpy.int64, na_value=-1)
            keep = sids >= 0
            keep[keep] = ~covered[sids[keep]]
            sids = sids[keep]
            present[sids] = True
            df = df.loc[keep].copy()
            df['sid'] = sids.astype(U32)
            if sparse_ids is not None:
                df['eid'] = numpy.searchsorted(
                    sparse_ids, df.eid.to_numpy()).astype(U32)
            df['eid'] += event_offset
            for col in df.columns:
                # Columns were positional (gmv_0, gmv_1, ...) before v3.24.
                if col.startswith('gmv_'):
                    name = imts[int(col[4:])]
                else:
                    name = col
                hdf5.extend(dstore[f'gmf_data/{name}'], df[col])
    # Sites can recur across chunks of the same file.
    covered |= present


def import_gmfs_hdf5(dstore, oq):
    """
    Import in the datastore a ground motion field HDF5 file. The merged
    site collection is stored, unless the datastore already contains the
    sites selected from it, as it happens in the calculators.

    :param dstore: the datastore
    :param oq: an OqParam instance
    :returns: event_ids
    """
    # NB: we tried to use ExternalLinks to avoid copying the GMFs,
    # but you cannot access an external link if the file is
    # already open, therefore you cannot run in parallel two calculations
    # starting from the same GMFs; moreover a calc_XXX.hdf5 downloaded
    # from the webui would be orphan of the GMFs; moreover
    # users changing the name of the external file or changing the
    # ownership would break calc_XXX.hdf5; therefore we copy everything
    # even if bloated (also because of SURA issues having the external
    # file under NFS and calc_XXX.hdf5 in the local filesystem)
    if 'oqparam' not in dstore:
        dstore['oqparam'] = oq
    fnames = oq.inputs['gmfs']
    size = sum(os.path.getsize(f) for f in fnames)
    logging.warning('Importing %d files, %s',
                    len(fnames), general.humansize(size))
    num_events = _gmf_event_counts(fnames)
    E = sum(num_events)
    sites, convs = site.merge_sitecols(
        fnames, oq.mosaic_model, check_gmfs=True)
    if 'sitecol' not in dstore:
        dstore['sitecol'] = sites
    h5 = getattr(dstore, 'hdf5', dstore)
    if not convs:  # a single file with site IDs 0..N-1
        with hdf5.File(fnames[0], 'r') as f:
            if 'gmv_0' in f['gmf_data']:  # old format <= v3.23
                imts = f['gmf_data'].attrs['imts']
                imtlist = imts.split()
                grp = h5.create_group('gmf_data')
                for nam, val in f['gmf_data'].attrs.items():
                    if nam == '__pdcolumns__':
                        grp.attrs['__pdcolumns__'] = 'eid sid ' + imts
                    else:
                        grp.attrs[nam] = val
                for col in f['gmf_data']:
                    if col.startswith('gmv_'):  # before v3.24
                        name = imtlist[int(col[4:])]
                    else:
                        name = col
                    f.copy(f'gmf_data/{col}', grp, name)
            else:
                f.copy('gmf_data', h5)
    else:  # renumber or merge the sites, tested in scenario/case_33
        create_gmf_data(dstore, oq.all_imts(), E=E,
                        R=oq.number_of_logic_tree_samples)
        covered = numpy.zeros(len(sites), bool)
        nE = 0
        for fname, conv, ne in zip(fnames, convs, num_events):
            _import_gmf_rows(dstore, fname, conv, covered, nE, ne)
            nE += ne
        oq.hazard_imtls = {imt: [0] for imt in oq.imtls}

    return _store_events(E, oq.number_of_logic_tree_samples, dstore)


def _store_events(E, n, dstore):
    events = numpy.zeros(E, rupture.events_dt)
    rel = numpy.unique(dstore['gmf_data/eid'][:])
    e = len(rel)
    assert E >= e, (E, e)
    if e and rel[-1] >= E:  # single-file import with legacy sparse IDs
        events['id'] = numpy.concatenate(
            [rel, numpy.arange(E - e) + rel[-1] + 1])
    else:
        events['id'] = numpy.arange(E, dtype=U32)
    logging.info('Storing %d events, %d relevant', E, e)
    dstore['events'] = events
    if n:
        dstore['weights'] = numpy.full(n, 1/n)
    else:
        dstore['weights'] = numpy.ones(1)
    return events['id']



def create_gmf_data(dstore, prim_imts, sec_imts=(), data=None,
                    N=None, E=None, R=None):
    """
    Create and possibly populate the datasets in the gmf_data group
    """
    oq = dstore['oqparam']
    if 'full_lt' not in dstore:  # from shakemap
        dstore['full_lt'] = logictree.FullLogicTree.fake()
    R = R or dstore['full_lt'].get_num_paths()
    M = len(prim_imts)
    if data is None:
        N = 0
    else:
        assert N is not None  # pass len(complete) here
    items = [('sid', U32 if N == 0 else data['sid']),
             ('eid', U32 if N == 0 else data['eid'])]
    for col in map(str, prim_imts):
        items.append((col, F32 if data is None else data[col]))
    for imt in sec_imts:
        items.append((str(imt), F32 if N == 0 else data[imt]))
    if oq.investigation_time:
        eff_time = oq.investigation_time * oq.ses_per_logic_tree_path * R
    else:
        eff_time = 0
    dstore.create_df('gmf_data', items,
                     num_events=E or len(dstore['events']),
                     imts=' '.join(map(str, prim_imts)),
                     investigation_time=oq.investigation_time or 0,
                     effective_time=eff_time)
    if oq.mea_tau_phi:
        dstore.create_df(
            'mea_tau_phi', GmfComputer.mtp_dt.descr, compression='gzip')

    if data is not None:
        _df = pandas.DataFrame(dict(items))
        avg_gmf = numpy.zeros((2, N, M + len(sec_imts)), F32)
        for sid, df in _df.groupby(_df.sid):
            df.pop('eid')
            df.pop('sid')
            avg_gmf[:, sid] = stats.avg_std(df.to_numpy())
        dstore['avg_gmf'] = avg_gmf


def store_events(dstore, eids):
    """
    Store E events associated to a single realization
    """
    if isinstance(eids, numpy.ndarray):
        E = len(eids)
        events = numpy.zeros(E, rupture.events_dt)
        events['id'] = eids
    else:  # scalar
        E = eids
        events = numpy.zeros(E, rupture.events_dt)
        events['id'] = numpy.arange(E, dtype=U32)
    dstore['events'] = events
    dstore['weights'] = [1.]
    return events
