# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2010-2023, GEM Foundation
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
import re
import ast
import copy
import json
import getpass
import hashlib
import logging
import operator
import tempfile
import itertools
from dataclasses import dataclass
from collections import defaultdict
from urllib.parse import quote_plus, unquote_plus
import toml
import numpy

from openquake.baselib import config, hdf5
from openquake.baselib.general import decode
from openquake.baselib.node import Node as N, context
from openquake.baselib.general import (
    duplicated, BASE183, group_array, AccumDict)
from openquake.hazardlib import valid, nrml, pmf, lt, InvalidFile
from openquake.hazardlib.lt import fix_bytes
from openquake.hazardlib.gsim.mgmpe.avg_poe_gmpe import AvgPoeGMPE
from openquake.hazardlib.gsim.serialization import dump_gsim_toml
from openquake.hazardlib.gsim.base import GMPE, CoeffsTable
from openquake.hazardlib.imt import from_string

U32 = numpy.uint32
TWO24 = 2**24

@dataclass
class GsimBranch:
    trt: str
    id: str
    gsim: GMPE
    weight: dict
    effective: bool


class InvalidLogicTree(Exception):
    pass


# manage the legacy logicTreeBranchingLevel nodes
def bsnodes(fname, branchinglevel):
    if branchinglevel.tag.endswith('logicTreeBranchingLevel'):
        if len(branchinglevel) > 1:
            raise InvalidLogicTree(
                '%s: Branching level %s has multiple branchsets'
                % (fname, branchinglevel['branchingLevelID']))
        return branchinglevel.nodes
    elif branchinglevel.tag.endswith('logicTreeBranchSet'):
        return [branchinglevel]
    else:
        raise ValueError('Expected BranchingLevel/BranchSet, got %s' %
                         branchinglevel)


def read_branchsets(filename):
    """
    Read editable branchsets in document order, retaining raw branch IDs
    and nested uncertainty models. Branchsets are not attached or checked
    against source files; callers can repair IDs before validating a tree.
    """
    filename = str(filename)
    bsets = []
    for level in nrml.read(filename).logicTree:
        for node in bsnodes(filename, level):
            bs = lt.BranchSet(node['uncertaintyType'],
                              lt.parse_filters(node.attrib), len(bsets))
            bs.id = node['branchSetID']
            for br in node:
                model = br.uncertaintyModel
                value = model if model.nodes else model.text
                bs.branches.append(lt.Branch(
                    br['branchID'], value, ~br.uncertaintyWeight, bs.id))
            bsets.append(bs)
    return bsets


class ImtWeight(object):
    """
    A composite weight by IMTs extracted from the gsim_logic_tree_file
    """
    def __init__(self, branch, fname):
        with context(fname, branch.uncertaintyWeight):
            nodes = list(branch.getnodes('uncertaintyWeight'))
            if 'imt' in nodes[0].attrib:
                raise InvalidLogicTree('The first uncertaintyWeight has an imt'
                                       ' attribute')
            self.dic = {'weight': float(nodes[0].text)}
            imts = []
            for n in nodes[1:]:
                self.dic[n['imt']] = float(n.text)
                imts.append(n['imt'])
            if len(set(imts)) < len(imts):
                raise InvalidLogicTree(
                    'There are duplicated IMTs in the weights')

    def __add__(self, other):
        new = object.__new__(self.__class__)
        if isinstance(other, self.__class__):
            new.dic = {k: self.dic[k] + other[k] for k in self.dic}
        else:  # assume a float
            new.dic = {k: self.dic[k] + other for k in self.dic}
        return new

    __radd__ = __add__

    def is_one(self):
        """
        Check that all the inner weights are 1 up to the precision
        """
        return all(abs(v - 1.) < pmf.PRECISION for v in self.dic.values() if v)

    def __getitem__(self, imt):
        try:
            return self.dic[imt]
        except KeyError:
            return self.dic['weight']

    def __repr__(self):
        return '<%s %s>' % (self.__class__.__name__, self.dic)


def keyno(branch_id, bsno, brno, base=BASE183):
    """
    :param branch_id: a branch ID string
    :param bsno: number of the branchset (starting from 0)
    :param brno: number of the branch in the branchset (starting from 0)
    :returns: a short unique alias for the branch_id
    """
    return base[brno] + str(bsno)


# currently not used
def get_trts(gsim_logic_tree_file):
    """
    Parse the file and returns the full set of tectonic region types
    """
    trts = set()
    lt = nrml.read(gsim_logic_tree_file).logicTree
    for nd in lt:
        for node in bsnodes(gsim_logic_tree_file, nd):
            trts.add(node['applyToTectonicRegionType'])
    return trts


class IMTWeigher:
    """
    A class to manage IMT-dependent weights in the gsim logic tree
    """
    def __init__(self, gsim_lt, num_samples=0, weights=None):
        imts = {}
        for br in gsim_lt.branches:
            imts.update(br.weight.dic)
        # uppercase is sorted before lowercase, so 'weight' is the last
        self.imti = {imt: i for (i, imt) in enumerate(sorted(imts))}
        self.num_samples = num_samples
        self.weights = weights

    # this is nontrivial only for Canada, see logictree/case_39
    def __call__(self, weights=None, imt=None):
        """
        :param weight: an array of weights of shape (R, 1) or (R, M+1)
        :returns: imt-index for imt-dependent weights
        """
        if weights is None:
            assert self.weights is not None
            weights = self.weights
        if self.num_samples:
            return weights[:, -1]
        try:
            i = self.imti[imt]
        except KeyError:
            # the default weight is stored in the last index
            i = len(self.imti) - 1
        return weights[:, i]


# the content of a data file, given as bytes, as an attribute value or as
# a HDF5 dataset, which is read only here
def _tobytes(data):
    if isinstance(data, bytes):
        return data
    if hasattr(data, 'shape'):  # HDF5 dataset
        data = data[()]
    return data.tobytes() if hasattr(data, 'tobytes') else bytes(data)


def get_digest(files):
    """
    :param files: a dictionary {relative path: bytes}
    :returns: the SHA256 hex digest of the names and contents of the files
    """
    digest = hashlib.sha256()
    for name in sorted(files):
        digest.update(f'{name}\0'.encode() + files[name])
    return digest.hexdigest()


def original_data_files(dirname, files, digest):
    """Return whether the original files match the datastore contents."""
    if not digest:
        digest = get_digest({name: _tobytes(data)
                             for name, data in files.items()})
    original = hashlib.sha256()
    try:
        for name in sorted(files):
            original.update(f'{name}\0'.encode())
            with open(os.path.join(dirname, name), 'rb') as f:
                for chunk in iter(lambda: f.read(1024 * 1024), b''):
                    original.update(chunk)
    except OSError:
        return False
    return original.hexdigest() == digest


def write_data_files(files, digest=None):
    """
    Write the data files of a saved logic tree in the directory
    <custom_tmp>/<username>/<digest>, where custom_tmp defaults to the
    system temporary directory, so that the same files always go to the
    same path and users of a shared server do not write into the same
    directories. Files already there are not written again, so their
    datasets are not even read.

    :param files: a dictionary {relative path: bytes or HDF5 dataset}
    :param digest: the digest of the files, computed if not given
    :returns: the absolute path of the directory
    """
    if digest is None:
        files = {name: _tobytes(data) for name, data in files.items()}
        digest = get_digest(files)
    elif not re.fullmatch('[0-9a-f]{64}', digest):
        raise ValueError(f'Invalid digest of the data files: {digest!r}')
    base = config.directory.custom_tmp or tempfile.gettempdir()
    dirname = os.path.abspath(os.path.join(base, getpass.getuser(), digest))
    for name, data in files.items():
        fname = os.path.normpath(os.path.join(dirname, name))
        if not fname.startswith(dirname + os.sep):
            raise ValueError(f'The data file {name} is outside {dirname}')
        if not os.path.exists(fname):
            os.makedirs(os.path.dirname(fname), exist_ok=True)
            # A workflow TOML can run different calculations using the same
            # GSIM in parallel. Give each writer its own temporary file.
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(fname))
            try:
                with os.fdopen(fd, 'wb') as f:
                    f.write(_tobytes(data))
                # Publish atomically so readers see a complete file.
                # Writers sharing this digest publish identical bytes.
                os.replace(tmp, fname)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
    return dirname


class GsimLogicTree(lt.AbstractLogicTree):
    """
    A GsimLogicTree instance has a method get_realizations returning
    `Realization` objects with attributes `value`, `weight` and `lt_path`,
    where `value` is a dictionary {trt: gsim}, `weight` is a number in the
    interval 0..1 and `lt_path` is a tuple with the branch ids of the
    given realization.

    :param str fname:
        full path of the gsim_logic_tree file
    :param tectonic_region_types:
        a sequence of distinct tectonic region types
    :param ltnode:
        usually None, but it can also be a
        :class:`openquake.hazardlib.nrml.Node` object describing the
        GSIM logic tree XML file, to avoid reparsing it
    """
    @classmethod
    def from_(cls, gsim, job_ini='<in-memory>'):
        """
        Generate a trivial GsimLogicTree from a single GSIM instance.
        """
        ltbranch = N('logicTreeBranch', {'branchID': 'b1'},
                     nodes=[N('uncertaintyModel', text=str(gsim)),
                            N('uncertaintyWeight', text='1.0')])
        lt = N('logicTree', {'logicTreeID': 'lt1'},
               nodes=[N('logicTreeBranchSet',
                        {'applyToTectonicRegionType': '*',
                         'branchSetID': 'bs1',
                         'uncertaintyType': 'gmpeModel'},
                        nodes=[ltbranch])])
        return cls(job_ini, ['*'], ltnode=lt)

    @classmethod
    def from_hdf5(cls, fname, mosaic_model, trt):
        """
        :returns: gsim logic tree associated to the given mosaic model
        """
        with hdf5.File(fname, 'r') as f:
            alldata = f['model_trt_gsim_weight'][:]
        data = alldata[alldata['model'] == mosaic_model.encode('utf8')]
        dat = data[data['trt'] == trt]
        assert len(dat) > 0, f'No gsims for {trt}, use {set(data["trt"])}'
        trt = decode(trt)
        gsims = decode(dat['gsim'])
        weights = decode(dat['weight'])
        ltbranches = [N('logicTreeBranch', {'branchID': 'b1'},
                        nodes=[N('uncertaintyModel', text=gsim),
                               N('uncertaintyWeight', text=weight)])
                      for gsim, weight in zip(gsims, weights)]
        lt = N('logicTree', {'logicTreeID': 'lt1'},
               nodes=[N('logicTreeBranchSet',
                        {'applyToTectonicRegionType': trt,
                         'branchSetID': 'bs1',
                         'uncertaintyType': 'gmpeModel'},
                        nodes=ltbranches)])
        try:
            return cls('fake', [trt], ltnode=lt)
        except Exception as exc:
            raise exc.__class__(f"{mosaic_model}: {exc}") from None

    @classmethod
    def read_dict(cls, fname, tectonic_region_types=['*']):
        """
        Read a file containing multiple logic trees and returns a dictionary
        ID -> <GsimLogicTree> where the ID is usually a mosaic model
        """
        dic = {}
        for ltnode in nrml.read(fname).nodes:
            dic[ltnode['logicTreeID']] = cls(
                fname, tectonic_region_types, ltnode)
        return dic

    @classmethod
    def check_multiple(cls, fname, tectonic_region_types=['*']):
        """
        If the file contains multiple logic trees, make sure that all
        have the same number of branches per tectonic region type.
        """
        msg = ('The logic trees are inconsistent, the solution is to add '
               'Dummy GMMs with zero weight.\n')
        dic = cls.read_dict(fname, tectonic_region_types)
        num_branches = AccumDict(accum=[])
        for label, gsim_lt in dic.items():
            for trt, gsims in gsim_lt.values.items():
                num_branches[trt].append(len(gsims))
        for trt, nb in num_branches.items():
            if len(set(nb)) > 1:
                lst = [f'{trt}.{label}: {nb[i]}' for i, label in enumerate(dic)]
                raise ValueError(msg + '\n'.join(lst))
        
    def __init__(self, fname, tectonic_region_types=['*'], ltnode=None):
        # tectonic_region_types usually comes from the source models
        self.filename = fname
        trts = sorted(tectonic_region_types)
        if len(trts) > len(set(trts)):
            raise ValueError(
                'The given tectonic region types are not distinct: %s' %
                ','.join(trts))
        self._ltnode = ltnode or nrml.read(fname).logicTree
        self.bsetdict = {}
        self.shortener = {}
        # sorted by trt; the values are derived from the branches
        self.branches, values = self._build_branches(trts)
        if trts != ['*']:
            # reduce _ltnode to the listed TRTs
            oknodes = []
            for blnode in self._ltnode:
                [bset] = bsnodes(self.filename, blnode)
                if bset['applyToTectonicRegionType'] in trts:
                    oknodes.append(bset)
            self._ltnode.nodes = oknodes

            # check the listed TRTs
            for trt in trts:
                if not values[trt]:
                    raise InvalidLogicTree('%s is missing the TRT %r' %
                                           (fname, trt))
        if trts and not self.branches:
            raise InvalidLogicTree(
                '%s is missing in %s' % (set(tectonic_region_types), fname))

        self.wget = IMTWeigher(self)

    @property
    def values(self):
        """
        :returns: a dictionary TRT -> list of GSIMs, derived from the branches
        """
        dic = {}
        for br in self.branches:
            dic.setdefault(br.trt, []).append(br.gsim)
        return dic

    @property
    def req_site_params(self):
        site_params = set()
        for trt in self.values:
            for gsim in self.values[trt]:
                site_params.update(gsim.REQUIRES_SITES_PARAMETERS)
        return site_params

    def has_imt_weights(self):
        """
        :returns: True if the logic tree has IMT-dependend weights
        """
        return any(len(br.weight.dic) > 1 for br in self.branches)

    def check_imts(self, imts):
        """
        Make sure the IMTs are recognized by all GSIMs in the logic tree
        """
        for trt in self.values:
            for gsim in self.values[trt]:
                for attr in dir(gsim):
                    coeffs = getattr(gsim, attr)
                    if not isinstance(coeffs, CoeffsTable):
                        continue
                    for imt in imts:
                        if imt.startswith('SA'):
                            try:
                                coeffs[from_string(imt)]
                            except KeyError:
                                raise ValueError(
                                    '%s is out of the period range defined '
                                    'for %s' % (imt, gsim))

    def to_node(self):
        """
        Converts the GsimLogicTree instance into a node object which
        can be written in XML format.
        NB: IMT-weight information is lost, but is not a problem if
        the logic tree is meant to be used for scenarios/event based.
        """
        root = N('logicTree', {'logicTreeID': 'lt'})
        bsno = 0
        for trt, branches in itertools.groupby(
                self.branches, operator.attrgetter('trt')):
            bsnode = N('logicTreeBranchSet',
                       {'applyToTectonicRegionType': trt,
                        'branchSetID': "bs%d" % bsno,
                        'uncertaintyType': 'gmpeModel'})
            bsno += 1
            brno = 0
            for br in branches:
                brnode = N('logicTreeBranch', {'branchID': 'br%d' % brno})
                brnode.nodes.append(
                    N('uncertaintyModel', text=br.gsim._toml))
                brnode.nodes.append(
                    N('uncertaintyWeight', text=br.weight['default']))
                bsnode.nodes.append(brnode)
                brno += 1
            root.nodes.append(bsnode)    
        return root

    def __toh5__(self):
        weights = set()
        for branch in self.branches:
            weights.update(branch.weight.dic)
        dt = [('trt', hdf5.vstr), ('branch', hdf5.vstr),
              ('uncertainty', hdf5.vstr)] + [
            (weight, float) for weight in sorted(weights)]
        branches = [(b.trt, b.id, repr(b.gsim)) +
                    tuple(b.weight[weight] for weight in sorted(weights))
                    for b in self.branches if b.effective]
        dic = {'branches': numpy.array(branches, dt)}
        attrs = {'bsetdict': json.dumps(self.bsetdict)}
        if hasattr(self, 'filename'):
            # missing in EventBasedRiskTestCase case_1f
            attrs['filename'] = self.filename
            files = self._read_data_files()
            if files:
                # store the data files as datasets; the names are quoted
                # since they can contain slashes
                dic['files'] = {quote_plus(name): data
                                for name, data in files.items()}
                attrs['files_digest'] = get_digest(files)
        return dic, attrs

    # read the data files of the GSIMs as a dictionary {name: bytes}, where
    # the names are the paths relative to the logic tree, as serialized
    def _read_data_files(self):
        files = {}
        for gsims in self.values.values():
            for gsim in gsims:
                kw = toml.loads(gsim._toml)[gsim.__class__.__name__]
                # i.e. kw = {'gmpe_table': 'Wcrust_low_rhypo.hdf5'}
                for k, v in kw.items():
                    # Optional files such as volc_arc_file can be empty.
                    if v and k.endswith(('_file', '_table')):
                        with open(gsim.kwargs[k], 'rb') as f:
                            data = f.read()
                        if files.setdefault(v, data) != data:
                            raise ValueError(
                                f'There are different data files named {v}')
        return files

    def __fromh5__(self, dic, attrs):
        # The data files are written on disk in a directory named after
        # their content, so that file-dependent GSIMs can be instantiated
        # even if the datastore is moved to a different machine
        if isinstance(dic, dict):  # files stored as datasets
            array = dic['branches'][()]
            files = {unquote_plus(k): v
                     for k, v in dic.get('files', {}).items()}
            digest = attrs.get('files_digest')
        else:  # old datastores, with the files stored as attributes
            # i.e. {'gmpe_table:Wcrust.hdf5': bytes} in scenario/case_35
            array = dic
            files = {k.split(':', 1)[1]: v
                     for k, v in attrs.items() if ':' in k}
            digest = None
        dirname = os.path.dirname(attrs['filename'])
        if files and not original_data_files(dirname, files, digest):
            dirname = write_data_files(files, digest)
        self.bsetdict = json.loads(attrs['bsetdict'])
        self.filename = attrs['filename']
        self.branches = []
        self.shortener = {}
        for bsno, branches in enumerate(group_array(array, 'trt').values()):
            for brno, branch in enumerate(branches):
                branch = fix_bytes(branch)
                br_id = branch['branch']
                gsim = valid.gsim(branch['uncertainty'], dirname)
                weight = object.__new__(ImtWeight)
                # branch dtype ('trt', 'branch', 'uncertainty', 'weight', ...)
                weight.dic = {w: branch[w] for w in array.dtype.names[3:]}
                gsim.weight = weight
                bt = GsimBranch(branch['trt'], br_id, gsim, weight, True)
                self.branches.append(bt)
                self.shortener[br_id] = keyno(br_id, bsno, brno)

    # tested in LogicTreeTestCase::test_case_12
    def reduce(self, trts):
        """
        Reduce the GsimLogicTree.

        :param trts: a subset of tectonic region types
        :returns: a reduced GsimLogicTree instance
        """
        new = copy.deepcopy(self)
        new.bsetdict = {trt: bset for trt, bset in self.bsetdict.items()
                        if trt in trts}
        if trts != {'*'}:
            new.branches = []
            for br in self.branches:
                if br.trt in trts:
                    branch = GsimBranch(br.trt, br.id, br.gsim, br.weight, 1)
                    new.branches.append(branch)
        return new

    def collapse(self, branchset_ids):
        """
        Collapse the GsimLogicTree by using AgvPoeGMPE instances if needed

        :param branchset_ids: branchset ids to collapse
        :returns: a collapse GsimLogicTree instance
        """
        new = object.__new__(self.__class__)
        vars(new).update(vars(self))
        # do not mutate the shared dictionaries of the original tree
        new.shortener = dict(self.shortener)
        new.bsetdict = dict(self.bsetdict)
        new.branches = []
        trti = 0
        for trt, grp in itertools.groupby(self.branches, lambda b: b.trt):
            bs_id = self.bsetdict[trt]
            brs = []
            gsims = []
            weights = []
            for br in grp:
                brs.append(br.id)
                gsims.append(br.gsim)
                weights.append(br.weight)
            if len(gsims) > 1 and bs_id in branchset_ids:
                kwargs = {}
                for brid, gsim, weight in zip(brs, gsims, weights):
                    kw = gsim.kwargs.copy()
                    kw['weight'] = weight.dic['weight']
                    kwargs[brid] = {gsim.__class__.__name__: kw}
                _toml = dump_gsim_toml({'AvgPoeGMPE': kwargs})
                gsim = AvgPoeGMPE(**kwargs)
                gsim._toml = _toml
                br_id = 'gA' + str(trti)
                new.shortener[br_id] = keyno(br_id, trti, 0)
                branch = GsimBranch(trt, br_id, gsim, sum(weights), True)
                new.branches.append(branch)
            else:
                new.branches.append(br)
            trti += 1
        return new

    def get_num_branches(self):
        """
        Return the number of effective branches for tectonic region type,
        as a dictionary.
        """
        num = {}
        for trt, branches in itertools.groupby(
                self.branches, operator.attrgetter('trt')):
            num[trt] = sum(1 for br in branches if br.effective)
        return num

    def get_num_paths(self):
        """
        Return the effective number of paths in the tree.
        """
        num_branches = self.get_num_branches()
        if not sum(num_branches.values()):
            return 0
        num = 1
        for val in num_branches.values():
            if val:  # the branch is effective
                num *= val
        return num

    def _build_branches(self, tectonic_region_types):
        # do the parsing, called at instantiation time to populate .values
        trts = []
        branches = []
        branchids = []
        branchsetids = set()
        values = defaultdict(list)
        basedir = os.path.dirname(self.filename)
        for bsno, blnode in enumerate(self._ltnode):
            [branchset] = bsnodes(self.filename, blnode)
            if branchset['uncertaintyType'] != 'gmpeModel':
                raise InvalidLogicTree(
                    '%s: only uncertainties of type "gmpeModel" '
                    'are allowed in gmpe logic tree' % self.filename)
            bsid = branchset['branchSetID']
            if bsid in branchsetids:
                raise InvalidLogicTree(
                    '%s: Duplicated branchSetID %s' %
                    (self.filename, bsid))
            else:
                branchsetids.add(bsid)
            trt = branchset.get('applyToTectonicRegionType')
            if trt:  # missing in logictree_test.py
                self.bsetdict[trt] = bsid
                trts.append(trt)
            self.bsetdict[trt] = bsid
            # NB: '*' is used in scenario calculations to disable filtering
            effective = (tectonic_region_types == ['*'] or
                         trt in tectonic_region_types)
            weights = []
            branch_ids = []
            for brno, branch in enumerate(branchset):
                weight = ImtWeight(branch, self.filename)
                weights.append(weight)
                branch_id = 'g' + BASE183[brno] + str(bsno)
                branch_ids.append(branch_id)
                try:
                    gsim = valid.gsim(branch.uncertaintyModel, basedir)
                except Exception as exc:
                    raise ValueError(
                        "%s in file %s" % (exc, self.filename)) from exc
                if gsim in values[trt]:
                    raise InvalidLogicTree('%s: duplicated gsim %s' %
                                           (self.filename, gsim))

                gsim.weight = weight
                values[trt].append(gsim)
                bt = GsimBranch(
                    branchset['applyToTectonicRegionType'],
                    branch_id, gsim, weight, effective)
                if effective:
                    branches.append(bt)
                    self.shortener[branch_id] = keyno(branch_id, bsno, brno)
                if os.environ.get('OQ_REDUCE'):  # take the first branch only
                    bt.weight.dic['weight'] = 1.
                    break
            tot = sum(weights)
            assert tot.is_one(), '%s in branchset %s' % (
                tot, branchset.attrib['branchSetID'])
            if duplicated(branch_ids):
                raise InvalidLogicTree(
                    'There where duplicated branchIDs in %s' %
                    self.filename)
            branchids.extend(branch_ids)

        if len(trts) > len(set(trts)):
            raise InvalidLogicTree(
                '%s: Found duplicated applyToTectonicRegionType=%s' %
                (self.filename, trts))
        dupl = duplicated(branchids)
        if dupl:
            logging.debug(
                'There are duplicated branchIDs %s in %s', dupl, self.filename)
        branches.sort(key=lambda b: b.trt)
        return branches, values

    def get_weight(self, trt, gsim, imt='weight'):
        """
        Branch weights for the given TRT and gsim
        """
        for br in self.branches:
            if br.trt == trt and br.gsim._toml == gsim._toml:
                return br.weight[imt]

    def sample(self, n, seed, sampling_method='early_weights'):
        """
        :param n: number of samples
        :param seed: random seed
        :param sampling_method: by default 'early_weights'
        :returns: n Realization objects
        """
        m = len(self.values)  # number of TRTs
        probs = lt.random((n, m), seed, sampling_method)
        brlists = [lt.sample([b for b in self.branches if b.trt == trt],
                             probs[:, i], sampling_method)
                   for i, trt in enumerate(self.values)]
        rlzs = []
        for i in range(n):
            weight = numpy.ones(1)
            lt_path = []
            lt_uid = []
            value = []
            for brlist in brlists:  # there is branch list for each TRT
                branch = brlist[i]
                lt_path.append(branch.id)
                lt_uid.append(branch.id if branch.effective else '.')
                weight[0] *= branch.weight['weight']
                value.append(branch.gsim)
            rlz = lt.Realization(tuple(value), weight, i, tuple(lt_uid))
            rlzs.append(rlz)
        return rlzs

    def get_rlzs_by_gsim_dic(self, samples=0, seed=42,
                             sampling_method='early_weights'):
        """
        :param samples:
            number of realizations to sample (if 0, use full enumeration)
        :param seed:
            seed to use for the sampling
        :param sampling_method:
            sampling method, by default 'early_weights'
        :returns:
            dictionary trt_smr -> gsim -> rlz_ordinals
        """
        if samples:
            rlzs = self.sample(samples, seed, sampling_method)
        else:
            rlzs = self.get_realizations()
        ddic = {}
        for i, trt in enumerate(self.values):
            ddic[i*TWO24] = {gsim: U32([rlz.ordinal for rlz in rlzs
                                        if rlz.value[i] == gsim])
                             for gsim in self.values[trt]}
        return ddic

    def get_realizations(self):
        """
        :returns: the list of the
            :class:`openquake.hazardlib.lt.Realization` instances
        """
        imti = self.wget.imti
        groups = []
        # NB: branches are already sorted
        for trt in self.values:
            groups.append([b for b in self.branches if b.trt == trt])
        # with T tectonic region types there are T groups and T branches
        rlzs = []
        for ordinal, branches in enumerate(itertools.product(*groups)):
            weight = numpy.ones(len(imti))
            lt_uid = []
            value = []
            for branch in branches:
                lt_uid.append(branch.id if branch.effective else '.')
                for imt, idx in imti.items():
                    weight[idx] *= branch.weight[imt]
                value.append(branch.gsim)
            rlzs.append(lt.Realization(
                tuple(value), weight, ordinal, tuple(lt_uid)))
        return rlzs

    def __repr__(self):
        lines = ['%s,%s,%s,w=%s' %
                 (b.trt, b.id, b.gsim, b.weight['weight'])
                 for b in self.branches if b.effective]
        return '<%s\n%s>' % (self.__class__.__name__, '\n'.join(lines))


def rel_paths(toml):
    # the paths inside the toml describing the gsim
    paths = []
    for line in toml.splitlines():
        try:
            name, path = line.split('=')
        except ValueError:
            pass
        else:
            if name.rstrip().endswith(('_file', '_table')):
                fname = ast.literal_eval(path.strip())
                if fname:
                    paths.append(fname)
    return paths


def abs_paths(smlt, fnames):
    # relative -> absolute paths
    base_path = os.path.dirname(smlt)
    paths = []
    for fname in fnames:
        if os.path.isabs(fname):
            raise InvalidFile('%s: %s must be a relative path' % (smlt, fname))
        fname = os.path.abspath(os.path.join(base_path, fname))
        if os.path.exists(fname):  # consider only real paths
            paths.append(fname)
    return paths


def collect_files(gsim_lt_path):
    """
    Given a path to a gsim logic tree, collect all of the
    path names it contains (relevent for tabular/file-dependent GSIMs).
    """
    n = nrml.read(gsim_lt_path)
    try:
        blevels = n.logicTree
    except Exception:
        raise InvalidFile('%s is not a valid source_model_logic_tree_file'
                          % gsim_lt_path)
    paths = set()
    for blevel in blevels:
        for bset in bsnodes(gsim_lt_path, blevel):
            assert bset['uncertaintyType'] == 'gmpeModel', bset
            for br in bset:
                with context(gsim_lt_path, br):
                    relpaths = rel_paths(br.uncertaintyModel.text)
                    paths.update(abs_paths(gsim_lt_path, relpaths))
    return sorted(paths)
