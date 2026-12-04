# The Hazard Library
# Copyright (C) 2012-2026 GEM Foundation
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as
# published by the Free Software Foundation, either version 3 of the
# License, or (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
"""
Module :mod:`openquake.hazardlib.source.multi_fault`
defines :class:`MultiFaultSource`.
"""
import copy
import numpy as np
from typing import Union

from openquake.baselib import hdf5, parallel, performance, general, config
from openquake.baselib.general import gen_slices
from openquake.hazardlib.pmf import PMF
from openquake.hazardlib.tom import PoissonTOM
from openquake.hazardlib.codes import MULTI_FAULT
from openquake.hazardlib.source.rupture import (
    NonParametricProbabilisticRupture, ParametricProbabilisticRupture)
from openquake.hazardlib.source.non_parametric import (
    NonParametricSeismicSource as NP)
from openquake.hazardlib.geo.surface.multi import (
    MultiSurface, build_msparams, build_secparams)
from openquake.hazardlib.geo.utils import (
    angular_distance, KM_TO_DEGREES, get_spherical_bounding_box)
from openquake.hazardlib.source.base import BaseSeismicSource
from openquake.hazardlib.calc.filters import FilteredAway

U16 = np.uint16
U32 = np.uint32
F32 = np.float32
F64 = np.float64
BLOCKSIZE = int(config.memory.max_multi_fault_ruptures)
SECTIONS = {}  # global dictionary hdf5path -> multifault sections
TWO16 = 2 ** 16
TWO32 = 2 ** 32


class MultiFaultSource(BaseSeismicSource):
    """
    The multi-fault source is a source typology specifically supporting the
    calculation of hazard using fault models with segments participating to
    multiple ruptures.

    :param source_id:
        A unique identifier for the source
    :param name:
        The name of the fault
    :param tectonic_region_type:
        A string that defines the TRT of the fault source
    :param rupture_idxs:
        A list of arrays. Each element contains the IDs of the sections
        participating to a rupture. The cardinality of this list is N.
        The IDs are integers.
    :param occurrence_probs:
        A list of N probabilities. Each element specifies the probability
        of 0, 1 ... occurrences of a rupture in the investigation time
    :param magnitudes:
        An iterable with cardinality N containing the magnitudes of the
        ruptures
    :param rakes:
        An iterable with cardinality N containing the rake of each
        rupture
    """
    code = MULTI_FAULT
    MODIFICATIONS = {}
    hdf5path = ''
    # Saved segments point to _multifault/segments/<number>/rupture_idxs.
    # Later splits share that dataset and select their own rows.
    rupture_key = ''
    rupture_slice = slice(0, None)

    def __init__(self, source_id: str, name: str, tectonic_region_type: str,
                 rupture_idxs: list, occurrence_probs: Union[list, np.ndarray],
                 magnitudes: list, rakes: list, faults: dict=(),
                 investigation_time=0, infer_occur_rates=False):
        nrups = len(magnitudes)
        assert nrups > 0, f'Passed no magnitudes to {source_id}'
        assert len(occurrence_probs) == len(rakes) == nrups
        self._rupture_idxs = rupture_idxs
        # NB: using 32 bits for the occurrence_probs would be a disaster:
        # the results are STRONGLY dependent on the precision,
        # in particular the AELO tests for CHN would break
        self.probs_occur = F64(occurrence_probs)  # 64 bit!
        self.mags = F32(magnitudes)
        self.rakes = F32(rakes)
        self.faults = faults
        self.infer_occur_rates = infer_occur_rates
        self.investigation_time = investigation_time
        self.source_id = source_id
        self.name = name
        self.tectonic_region_type = tectonic_region_type
        if infer_occur_rates:
            # P0 = 0 means the rupture certainly occurs: no Poissonian rate
            bad = np.where(self.probs_occur[:, 0] <= 0)[0]
            assert len(bad) == 0, (
                f'{source_id}: P0=0 for rupture {bad[0]}, not Poissonian')

    @property
    def occur_rates(self):
        """
        :returns: annual poissonian occurrence rates, if infer_occur_rates
        is set. The probabilities of zero occurrences refer to the
        investigation time, so -log(P0) is divided by it.
        """
        assert self.infer_occur_rates
        assert self.investigation_time > 0, self.investigation_time
        T = self.investigation_time
        rates = -np.log([p[0] for p in self.probs_occur]) / T
        rates[rates <= 0] = 1E-30
        return rates

    @property
    def rupture_idxs(self):
        """
        Read the section indices for each rupture from hdf5path.
        """
        assert self.hdf5path
        key = self.rupture_key
        with hdf5.File(self.hdf5path, 'r') as h5:
            try:
                return h5[key][self.rupture_slice]
            except KeyError:
                raise KeyError(f'{key} not found in {self.hdf5path}')

    def get_secparams(self):
        """Read the precomputed parameters for all sections."""
        with hdf5.File(self.hdf5path, 'r') as h5:
            return h5['_multifault/secparams'][:]

    def set_sections(self, sections):
        """Attach the sections and save this source to a standalone file."""
        self.sections = sections
        dic = {i: sec for i, sec in enumerate(sections)}
        save_and_split([self], dic, f'{self.source_id}.hdf5',
                       del_rupture_idxs=False, split=False)

    def set_msparams(self, secparams, close_sec=None, ry0=False,
                     mon1=performance.Monitor(),
                     mon2=performance.Monitor()):
        self.msparams = build_msparams(
            self.rupture_idxs, secparams, close_sec, ry0, mon1, mon2)

    def is_gridded(self):
        return True  # convertible to HDF5

    def todict(self):
        """
        :returns: dictionary of array, called when converting to HDF5
        """
        ridxs = []
        for rupture_idxs in self._rupture_idxs:
            ridxs.append(' '.join(map(str, rupture_idxs)))
        # each pmf has the form [(prob0, 0), (prob1, 1), ...]
        return dict(mag=self.mags, rake=self.rakes,
                    probs_occur=self.probs_occur,
                    rupture_idxs=np.array(ridxs, dtype=hdf5.vstr))

    def get_unique_idxs(self):
        """
        :returns: indices of the underlying surfaces
        """
        return np.unique(np.concatenate(self.rupture_idxs))

    def get_sections(self, idxs=None):
        """
        :param idxs: indices of the surfaces to return (default all)
        :returns: the underlying sections as KiteSurfaces
        """
        if idxs is None and self.hdf5path in SECTIONS:
            return SECTIONS[self.hdf5path]
        sections = []
        with hdf5.File(self.hdf5path, 'r') as f:
            dset = f['_multifault/sections']
            if idxs is None:
                rows = enumerate(dset)
            else:  # in classical read only the specified sections
                rows = ((idx, dset[idx]) for idx in idxs)
            for idx, arr in rows:
                sec = general.zunpik(arr)
                sec.idx = idx
                sections.append(sec)
        if idxs is None:  # in event_based use the cache
            SECTIONS[self.hdf5path] = sections
        return sections

    def iter_ruptures(self, **kwargs):
        """
        An iterator for the ruptures.
        """
        # Check
        if not self.hdf5path:
            raise RuntimeError('You forgot to save the multifault sources')

        # iter on the ruptures
        step = kwargs.get('step', 1)
        n = len(self.mags)
        sec = self.get_sections()  # read KiteSurfaces
        rupture_idxs = self.rupture_idxs
        msparams = self.msparams
        if self.infer_occur_rates:
            occur_rates = self.occur_rates
            tom = PoissonTOM(self.investigation_time)
        for i in range(0, n, step**2):
            if msparams[i]['area'] == 0:  # rupture far away
                continue
            idxs = rupture_idxs[i]
            sfc = MultiSurface([sec[idx] for idx in idxs], msparams[i])
            rake = self.rakes[i]
            hypo = sfc.get_middle_point()
            data = [(p, o) for o, p in enumerate(self.probs_occur[i])]
            if self.infer_occur_rates:
                rup = ParametricProbabilisticRupture(
                    self.mags[i], rake, self.tectonic_region_type,
                    hypo, sfc, occur_rates[i], tom)
            else:
                rup = NonParametricProbabilisticRupture(
                    self.mags[i], rake, self.tectonic_region_type,
                    hypo, sfc, PMF(data))
            yield rup

    def gen_slices(self):
        if len(self.mags) <= BLOCKSIZE:  # already split
            yield self.source_id, slice(0, len(self.mags))
            return
        for i, slc in enumerate(gen_slices(0, len(self.mags), BLOCKSIZE)):
            yield '%s:%d' % (self.source_id, i), slc

    def __iter__(self):
        if len(self.mags) <= BLOCKSIZE or hasattr(self, 'rupids_by_tag'):
            # do not split
            yield self
            return
        # split in blocks of BLOCKSIZE ruptures each
        for srcid, slc in self.gen_slices():
            src = self.__class__(
                srcid,
                self.name,
                self.tectonic_region_type,
                self._rupture_idxs[slc] if hasattr(
                    self, '_rupture_idxs') else [],  # tested in test_ucerf
                self.probs_occur[slc],
                self.mags[slc],
                self.rakes[slc],
                self.faults,
                self.investigation_time,
                self.infer_occur_rates)
            src.hdf5path = self.hdf5path
            if self.rupture_key:
                start = self.rupture_slice.start
                src.rupture_key = self.rupture_key
                src.rupture_slice = slice(start + slc.start, start + slc.stop)
            yield src

    def count_ruptures(self):
        """
        :returns: the number of the ruptures in the source
        """
        return len(self.mags)

    def get_min_max_mag(self):
        return np.min(self.mags), np.max(self.mags)

    @property
    def data(self):  # compatibility with NonParametricSeismicSource
        for i, rup in enumerate(self.iter_ruptures()):
            yield rup, self.probs_occur[i]

    polygon = NP.polygon
    wkt = NP.wkt
    mesh_size = NP.mesh_size

    def get_bounding_box(self, maxdist):
        """
        Bounding box containing the surfaces, enlarged by the maximum distance
        """
        p = self.msparams[self.msparams['area'] > 0]  # non-discarded
        if len(p) == 0:
            raise FilteredAway
        lons = np.concatenate([p['west'], p['east']])
        lats = np.concatenate([p['north'], p['south']])
        west, east, north, south = get_spherical_bounding_box(lons, lats)
        a1 = maxdist * KM_TO_DEGREES
        a2 = angular_distance(maxdist, north, south)
        return west - a2, south - a1, east + a2, north + a1


def _set_rupids_by_tag(src, allrids, dists, s2i):

    # compute distances so that in the next step
    # the tags are ordered by closest section to the site
    closest = []  # (dist, ftag, fids)
    for tag, idxs in src.faults.items():
        fids = U32([s2i[idx] for idx in idxs])
        rid = np.argmin(dists[fids])
        closest.append((dists[fids][rid], tag, fids))

    # build dictionary src.rupids_by_tag with the indices of
    # ruptures belonging to each fault source; care is taken
    # so that the indices are disjoint
    off_rupids = []
    used_rupids = []
    src.rupids_by_tag = {}
    for _dist, tag, fids in sorted(closest):
        # instantiate rupture id list
        rids_by_tag = []

        # loop through all ruptures in the source 
        for rupid, rids in enumerate(allrids):
            # overlap between the section ids of the rupture and the fault?
            if len(np.intersect1d(rids, fids, assume_unique=True)):
                if rupid not in used_rupids:
                    rids_by_tag.append(rupid)
                    used_rupids.append(rupid)
        # only create the new key for that fault tag if there are ruptures
        if len(rids_by_tag) > 0:
            src.rupids_by_tag[tag] = rids_by_tag

    # put the rest in another tag
    off_rupids = np.setdiff1d(np.arange(len(allrids)), used_rupids,
                            assume_unique=True)
    if len(off_rupids):
        src.rupids_by_tag['off_rupids'] = off_rupids


def _prepare(mfsources, sectiondict, hdf5path, site1, del_rupture_idxs):
    assert mfsources
    assert len(sectiondict) < TWO32, len(sectiondict)
    s2i = {idx: i for i, idx in enumerate(sectiondict)}
    all_rids = []
    for src in mfsources:
        try:
            rids = [U32([s2i[idx] for idx in idxs])
                    for idxs in src._rupture_idxs]
        except KeyError as exc:
            raise IndexError('The section index %s in source %r is invalid'
                             % (exc.args[0], src.source_id))
        all_rids.append(rids)
        src.hdf5path = hdf5path

    # add rupids_by_tag
    if site1 is not None:
        dists = np.array([sec.get_min_distance(site1)[0]
                          for sec in sectiondict.values()])
        for mfsource, rids in zip(mfsources, all_rids):
            if mfsource.faults:
                _set_rupids_by_tag(mfsource, rids, dists, s2i)

    # save memory
    for src in mfsources:
        if del_rupture_idxs:
            delattr(src, '_rupture_idxs')
    return all_rids


# Split the sources and save the data required to read each segment.
def _save_segments(h5, mfsources, all_rids, split, geometry_only):
    split_dic = general.AccumDict(accum=[])
    segno = 0
    for src, rids in zip(mfsources, all_rids):
        if hasattr(src, 'rupids_by_tag'):
            items = [(f'{src.source_id}@{tag}', idxs)
                     for tag, idxs in src.rupids_by_tag.items()]
        elif split:
            items = [(tag, np.arange(slc.start, slc.stop))
                     for tag, slc in src.gen_slices()]
        else:
            items = [(src.source_id, np.arange(src.count_ruptures()))]
        for source_id, rupids in items:
            segment = copy.copy(src)
            segment.source_id = source_id
            segment.probs_occur = src.probs_occur[rupids]
            segment.mags = src.mags[rupids]
            segment.rakes = src.rakes[rupids]
            path = f'_multifault/segments/{segno}'
            segno += 1
            segment.rupture_key = f'{path}/rupture_idxs'
            segment.rupture_slice = slice(0, None)
            h5.save_vlen(segment.rupture_key, [rids[i] for i in rupids])
            if source_id == src.source_id:  # the original was not split
                src.rupture_key = segment.rupture_key
                src.rupture_slice = segment.rupture_slice
            if not geometry_only:
                _save_segment_data(h5, path, segment)
            split_dic[src.source_id].append(segment)
    return split_dic


# Standalone files also carry the arrays and attributes that load() needs.
def _save_segment_data(h5, path, segment):
    h5[f'{path}/probs_occur'] = segment.probs_occur
    h5[f'{path}/mags'] = segment.mags
    h5[f'{path}/rakes'] = segment.rakes
    attrs = h5[path].attrs
    attrs['source_id'] = segment.source_id
    attrs['name'] = segment.name
    attrs['tectonic_region_type'] = segment.tectonic_region_type
    attrs['investigation_time'] = segment.investigation_time
    attrs['infer_occur_rates'] = segment.infer_occur_rates


def save_and_split(mfsources, sectiondict, hdf5path, site1=None,
                   del_rupture_idxs=True, split=True):
    """
    Serialize multifault sources in a standalone file, or save their
    geometry in an open calculation file. The calculation stores the
    remaining source data in _csm.

    Sets hdf5path and may set rupids_by_tag on the input sources. Deletes
    _rupture_idxs only when del_rupture_idxs is true. Unsplit sources also
    receive rupture_key. For split sources, use the returned segments.

    :returns: (split_dic, secparams)
    """
    embedded = isinstance(hdf5path, hdf5.File)
    filename = hdf5path.filename if embedded else hdf5path
    all_rids = _prepare(mfsources, sectiondict, filename, site1,
                        del_rupture_idxs)  # ultra-fast
    if embedded:
        return _save_geometry(hdf5path, mfsources, sectiondict, all_rids,
                              split, geometry_only=True)
    with hdf5.File(hdf5path, 'w') as h5:
        return _save_geometry(h5, mfsources, sectiondict, all_rids, split,
                              geometry_only=False)


# Share the section geometry and its derived parameters across the sources.
def _save_geometry(h5, mfsources, sectiondict, all_rids, split, geometry_only):
    split_dic = _save_segments(h5, mfsources, all_rids, split, geometry_only)
    h5.save_vlen('_multifault/sections',
                 [general.zpik(sec) for sec in sectiondict.values()])
    spdict = parallel.Starmap.apply(
        build_secparams, (sectiondict.items(),),
        h5=h5 if geometry_only else None).reduce()
    secparams = np.array([spdict[k] for k in sectiondict])
    h5['_multifault/secparams'] = secparams
    h5.flush()
    return split_dic, secparams


def load(hdf5path):
    """
    :returns: list of sources saved in a standalone multifault file
    """
    srcs = []
    with hdf5.File(hdf5path, 'r') as h5:
        for data in h5['_multifault/segments'].values():
            attrs = data.attrs
            src = MultiFaultSource(
                attrs['source_id'], attrs['name'],
                attrs['tectonic_region_type'], data['rupture_idxs'][:],
                data['probs_occur'][:], data['mags'][:], data['rakes'][:],
                investigation_time=attrs['investigation_time'],
                infer_occur_rates=attrs['infer_occur_rates'])
            src.hdf5path = hdf5path
            src.rupture_key = f'{data.name}/rupture_idxs'
            srcs.append(src)
    return sorted(srcs, key=lambda src: src.source_id)
