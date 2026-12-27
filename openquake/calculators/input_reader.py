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
"""
Read the sites, the exposure, the risk model, the amplification functions
and the source model of a calculation.
"""
import json
import logging

import numpy
import pandas
from shapely import wkt

from openquake.baselib import general, hdf5
from openquake.hazardlib import InvalidFile, site
from openquake.hazardlib.gsim_lt import GsimLogicTree
from openquake.hazardlib.gsim.base import check_sites
from openquake.hazardlib.site_amplification import (
    Amplifier, AmplificationFunction)
from openquake.hazardlib.amp_lt import AmplificationLogicTree
from openquake.risklib import reinsurance
from openquake.commonlib import readinput, datastore
from openquake.calculators.shakemap import store_gmfs_from_shakemap

# datasets depending on the site IDs: a child calculation reading them
# from its parent cannot change the sites, see check_child_sites
SITE_KEYED = ('gmf_data', 'station_data', 'avg_gmf', 'rup', '_rates',
              'hcurves-rlzs', 'hcurves-stats')
EBDOC = ('https://docs.openquake.org/oq-engine/master/manual/user-guide/'
         'advanced/advanced-calculations.html#understanding-the-hazard')
ASSOC_DIST = 8  # acceptable distance to associate the site params to the site
# NB: event_based/case_27 is sensitive to ASSOC_DIST


def check_time_event(oqparam, occupancy_periods):
    """
    Check the `time_event` parameter in the datastore, by comparing
    with the periods found in the exposure.
    """
    time_event = oqparam.time_event
    if time_event not in (None, 'avg') and (
            time_event not in occupancy_periods):
        raise ValueError(
            'time_event is %s in %s, but the exposure contains %s' %
            (time_event, oqparam.inputs['job_ini'],
             ', '.join(occupancy_periods)))


def check_child_sites(oq, child, parent):
    """
    A child calculation can have sites different from the parent sites
    only if the parent contains just ruptures, since the other parent
    datasets refer to the parent site IDs. Raise an InvalidFile otherwise.
    """
    keyed = [key for key in SITE_KEYED if key in parent]
    if not keyed or child is None:
        return
    grid = parent['sitecol'].complete
    if not (len(child) == len(grid) and
            numpy.allclose(child.lons, grid.lons, atol=1E-5) and
            numpy.allclose(child.lats, grid.lats, atol=1E-5)):
        raise InvalidFile(
            '%s: the sites are different from the sites of the parent '
            'calculation #%d, which has %s' % (
                oq.inputs['job_ini'], parent.calc_id, ', '.join(keyed)))


def read_parent_sitecol(oq, dstore):
    """
    :returns: the hazard site collection in the parent calculation
    """
    if readinput.is_fake_hc(oq):  # set by oq check_input
        return readinput.get_site_collection(oq, dstore.hdf5)
    with datastore.read(oq.hazard_calculation_id) as parent:
        if 'sitecol' in parent:
            haz_sitecol = parent['sitecol']
        else:
            haz_sitecol = readinput.get_site_collection(oq, dstore.hdf5)
        if (oq.has_amplification and
                'ampcode' not in haz_sitecol.array.dtype.names):
            complete = haz_sitecol.complete
            complete.add_col('ampcode', site.ampcode_dt)
            haz_sitecol = haz_sitecol.select_sids(haz_sitecol.sids)
    return haz_sitecol


def check_amplification(ampl_df, sitecol):
    """
    Make sure the amplification codes in the site collection match the
    ones in the amplification table.

    :param ampl_df: the amplification table as a pandas DataFrame
    :param sitecol: the site collection
    """
    codeset = set(ampl_df.index)
    if len(codeset) == 1:
        # there is a single amplification function, there is no need to
        # extend the sitecol with an ampcode field
        return
    codes = set(sitecol.ampcode)
    missing = codes - codeset
    if missing:
        raise ValueError('The site collection contains references to missing '
                         'amplification functions: %s' % b' '.join(missing).
                         decode('utf8'))


def check_num_sites(oq, sitecol):
    """
    Raise an error if there are too many sites to use a correlation model
    or to disaggregate
    """
    if (oq.calculation_mode == 'event_based' and
            oq.within_event_correlation_model and
            len(sitecol) > oq.max_sites_correl):
        raise ValueError('You cannot use a correlation model with '
                         f'{len(sitecol)} sites [{oq.max_sites_correl=}]')
    if (oq.calculation_mode == 'disaggregation' and
            oq.max_sites_disagg < len(sitecol)):
        raise ValueError(
            'Please set max_sites_disagg=%d in %s' % (
                len(sitecol), oq.inputs['job_ini']))


def check_consequences(oq, assetcol, crmodel):
    """
    Make sure the exposure has the fields required by the consequences
    """
    if 'homeless' in crmodel.get_consequences() and (
            'value-residents' not in assetcol.array.dtype.names):
        msg = '<field oq="residents" input="OCCUPANTS_PER_ASSET"/>'
        fnames = '\n'.join(oq.inputs['exposure'])
        raise InvalidFile("%s: Missing %s in the exposureFields node"
                          % (fnames, msg))


def read_amplifier(oq, sitecol):
    """
    Read the amplification functions from a plain CSV or an amp-LT XML

    :returns: an AmplificationLogicTree (with a single branch for the CSV)
              or None if there is no amplification or if it is applied with
              the kernel method, i.e. by the ContextMaker
    """
    if 'ampl_logic_tree' in oq.inputs:
        amp_lt = readinput.get_amp_lt(oq)
        logging.info('Reading %d amplification branches from %s',
                     amp_lt.get_num_paths(), amp_lt.filename)
        # Each branch is validated on its own: ampcode coverage
        # of the sitecol, then IMT coverage via Amplifier init
        for df in amp_lt.dframes:
            check_amplification(df, sitecol)
        full_lt = readinput.get_full_lt(oq)
        # Sample ordinals identify draws; branch IDs select amplifiers.
        ampl_ord = {name: i for i, name in enumerate(amp_lt.names)}
        amp_lt.rlz_ampl_ord = numpy.array(
            [ampl_ord[r.extra_rlz.lt_path[0]]
             for r in full_lt.get_realizations()], numpy.uint32)
        return amp_lt
    elif 'amplification' in oq.inputs:
        logging.info('Reading %s', oq.inputs['amplification'])
        df = AmplificationFunction.read_df(oq.inputs['amplification'])
        check_amplification(df, sitecol)
        if oq.amplification_method == 'kernel':
            # TODO: need to add additional checks on the main
            # calculation methodology since the kernel method is
            # currently tested only for classical PSHA
            return
        # Convolution: single branch, no LT
        return AmplificationLogicTree(
            names=['ampl'], weights=[1.0], dframes=[df],
            amplifiers=[Amplifier(oq.imtls, df, oq.soil_intensities)])


def read_source_model(oq, dstore):
    """
    Read the source model and store `full_lt` and `source_mags`

    :returns: a CompositeSourceModel instance
    """
    csm = readinput.get_composite_source_model(oq, dstore)
    dstore['full_lt'] = csm.full_lt
    if oq.site_labels:
        trts = {sg.trt for sg in csm.src_groups}
        dic = GsimLogicTree.read_dict(oq.inputs['gsim_logic_tree'], trts)
        assert list(dic)[0] == 'Default', list(dic)
        for label in list(dic)[1:]:
            dstore['gsim_lt' + label] = dic[label]
    with readinput.gc_disabled():  # there can be millions of objects
        mags_by_trt = csm.get_mags_by_trt(oq.maximum_distance)
    assert mags_by_trt, 'Filtered out all magnitudes!'
    for trt, mags in mags_by_trt.items():
        dstore['source_mags/' + trt] = numpy.array(mags)
        interp = oq.maximum_distance(trt)
        if len(interp.x) > 2:
            md = '%s->%d, ... %s->%d, %s->%d' % (
                interp.x[0], interp.y[0],
                interp.x[-2], interp.y[-2],
                interp.x[-1], interp.y[-1])
            logging.info('max_dist %s: %s', trt, md)
    return csm


# make sure the interdependencies refer to existing damage states and assets
def _check_interdependencies(interdep_df, fname, damage_states,
                             source_assets, target_assets):
    valid_states = set(damage_states) | {'non_operational'}
    for state in interdep_df.source_damage_state.unique():
        if state not in valid_states:
            raise InvalidFile(
                f'{fname}\nsource_damage_state={state!r} not in the '
                f'fragility functions {damage_states}')
    for kind, asset_ids in [('source', source_assets),
                            ('target', target_assets)]:
        missing = set(interdep_df[f'{kind}_asset_id'].unique()) - {
            general.decode(asset_id) for asset_id in asset_ids}
        if missing:
            raise InvalidFile(
                f'{fname}\n{kind}_asset_id(s) {sorted(missing)!r} do not '
                f'exist in the {kind} exposure model')


class InputReader:
    """
    Read the sites, the exposure and the risk model of a calculation, by
    storing them in the datastore. After calling `.read()` the results are
    in the attributes listed in `InputReader.names`; the ones which are
    missing are None.

    :param oqparam: an OqParam instance (some parameters can be updated)
    :param dstore: the datastore of the calculation, with its parent, if any
    :param crmodel: a CompositeRiskModel, empty for hazard calculations
    :param monitor: a function operation -> Monitor
    """
    names = ('sitecol', 'assetcol', 'crmodel', 'policy_df', 'treaty_df',
             'interdep_df')

    # NB: oqparam, datastore, monitor, sitecol and assetcol have the same
    # names as in the calculators, since store_gmfs_from_shakemap accepts both
    def __init__(self, oqparam, dstore, crmodel, monitor):
        self.oqparam = oqparam
        self.datastore = dstore
        self.crmodel = crmodel
        self.monitor = monitor
        self.sitecol = None
        self.assetcol = None
        self.policy_df = None
        self.treaty_df = None
        self.interdep_df = None

    def read(self):
        """
        Read everything, in the right order

        :returns: self
        """
        self._read_sites_assets()
        if self.oqparam.job_type == 'risk':
            self._map_taxonomies()
            if 'interdependencies' in self.oqparam.inputs:
                self._read_interdependencies()  # we are in the child
        self._read_site_params()
        return self

    def _read_sites_assets(self):
        # read the site collection, possibly extracted from the exposure
        oq = self.oqparam
        haz_sitecol = self._read_haz_sitecol()
        if 'exposure' in oq.inputs:
            exposure = self.read_exposure(haz_sitecol)
            self.datastore['assetcol'] = self.assetcol
            self.datastore['exposure'] = exposure
            if hasattr(exposure, 'exposures'):
                self.datastore.getitem('assetcol')['exposures'] = numpy.array(
                    exposure.exposures, hdf5.vstr)
        elif 'assetcol' in self.datastore.parent:
            self._reuse_exposure()
        else:
            self._read_no_exposure(haz_sitecol)
        if self.assetcol is not None:
            # the occupants are computed only for the exposure time events
            oq.set_time_events(self.assetcol.occupancy_periods)
            self.datastore['oqparam'] = oq
        nsites = len(self.sitecol) if self.sitecol else 0
        if (oq.calculation_mode.startswith(('event_based', 'ebrisk')) and
                oq.ground_motion_fields and nsites > 1000 and
                len(oq.min_iml) == 0):
            oq.raise_invalid(f'minimum_intensity must be set, see {EBDOC}')

        if self.datastore.parent:
            self._check_parent()

    def _read_haz_sitecol(self):
        # returns the hazard sites, or None
        oq = self.oqparam
        if (not oq.imtls and 'shakemap' not in oq.inputs and 'ins_loss'
                not in oq.inputs and oq.ground_motion_fields):
            raise InvalidFile('There are no intensity measure types in %s' %
                              oq.inputs['job_ini'])
        elif oq.hazard_calculation_id:
            return read_parent_sitecol(oq, self.datastore)
        elif 'gmfs' in oq.inputs and oq.inputs['gmfs'][0].endswith('.hdf5'):
            sitecol, _ = site.merge_sitecols(
                oq.inputs['gmfs'], oq.mosaic_model, check_gmfs=True)
            return sitecol
        return readinput.get_site_collection(oq, self.datastore.hdf5)

    def read_exposure(self, haz_sitecol):
        """
        Read the exposure and the insurance files (if any) and set the
        attributes .sitecol, .assetcol, .policy_df, .treaty_df

        :param haz_sitecol: the hazard sites, or None
        :returns: an Exposure instance
        """
        oq = self.oqparam
        inp_types = set(self.crmodel.loss_types) - {'injured', 'affectedpop'}
        self.sitecol, self.assetcol, discarded, exposure = \
            readinput.get_sitecol_assetcol(
                oq, haz_sitecol, inp_types, self.datastore)

        # this is overriding the sitecol in test_case_miriam
        self.datastore['sitecol'] = self.sitecol
        if len(discarded):
            self.datastore['discarded'] = discarded
            if 'scenario' in oq.calculation_mode:
                # this is normal for the case of scenario from rupture
                if not oq.calculation_mode.startswith('scenario'):
                    logging.info('%d assets were discarded because too far '
                                 'from the rupture; use `oq show discarded` '
                                 'to show them and `oq plot_assets` to plot '
                                 'them' % len(discarded))
            elif not oq.discard_assets:  # raise an error
                self.datastore['assetcol'] = self.assetcol
                raise RuntimeError(
                    '%d assets were discarded; use `oq show discarded` to'
                    ' show them and `oq plot_assets` to plot them' %
                    len(discarded))
        if 'insurance' in oq.inputs:
            self.load_insurance_data(oq.inputs['insurance'].items())
        elif 'reinsurance' in oq.inputs:
            self.load_insurance_data(oq.inputs['reinsurance'].items())
        return exposure

    def load_insurance_data(self, lt_fnames):
        """
        Read the insurance files and populate the policy_df
        """
        oq = self.oqparam
        policy_acc = general.AccumDict(accum=[])
        # here is an example of policy_idx: {'?': 0, 'B': 1, 'A': 2}
        if 'reinsurance' in oq.inputs:
            loss_type = list(lt_fnames)[0][0]
            policy_df, treaty_df, fieldmap = readinput.get_reinsurance(
                oq, self.assetcol)
            treaties = set(treaty_df.id)
            assert len(treaties) == len(treaty_df), 'Not unique treaties'
            self.datastore.create_df('treaty_df', treaty_df,
                                     field_map=json.dumps(fieldmap))
            self.treaty_df = treaty_df
            # add policy_grp column
            for _, pol in policy_df.iterrows():
                grp = reinsurance.build_policy_grp(pol, treaty_df)
                policy_acc['policy_grp'].append(grp)
            for col in policy_df.columns:
                policy_acc[col].extend(policy_df[col])
            policy_acc['loss_type'].extend([loss_type] * len(policy_df))
        else:  # insurance
            policy_idx = self.assetcol.tagcol.policy_idx
            for loss_type, fname in lt_fnames:
                #  `deductible` and `insurance_limit` as fractions
                policy_df = pandas.read_csv(fname, keep_default_na=False)
                policy_df['policy'] = [
                    policy_idx[pol] for pol in policy_df.policy]
                for col in ['deductible', 'insurance_limit']:
                    reinsurance.check_fractions(
                        [col], [policy_df[col].to_numpy()], fname)
                for col in policy_df.columns:
                    policy_acc[col].extend(policy_df[col])
                policy_acc['loss_type'].extend([loss_type] * len(policy_df))
        assert policy_acc
        self.policy_df = pandas.DataFrame(policy_acc)
        self.datastore.create_df('policy', self.policy_df)

    def _reuse_exposure(self):
        # take the assets from the parent calculation
        oq = self.oqparam
        logging.info('Reusing hazard exposure')
        haz_sitecol = read_parent_sitecol(oq, self.datastore)
        assetcol = self.datastore.parent['assetcol']
        assetcol.update_tagcol(oq.aggregate_by)
        # with a region the sites are reduced, and then also the assets
        sitecol = (haz_sitecol.within(wkt.loads(oq.region)) if oq.region
                   else haz_sitecol)
        if oq.shakemap_id or 'shakemap' in oq.inputs or oq.shakemap_uri:
            # this also sets and stores self.sitecol and self.assetcol
            store_gmfs_from_shakemap(self, haz_sitecol, assetcol)
        elif oq.region and general.not_equal(
                sitecol.sids, haz_sitecol.sids):
            self.sitecol = sitecol
            self.assetcol = assetcol.reduce(sitecol)
            self.datastore['assetcol'] = self.assetcol
            logging.info('Extracted %d/%d assets',
                         len(self.assetcol), len(assetcol))
        else:
            self.assetcol = assetcol
            self.sitecol = haz_sitecol
            if ('site_id' in oq.aggregate_by and 'site_id' not
                    in assetcol.tagcol.tagnames):
                assetcol.tagcol.add_tagname('site_id')
                assetcol.tagcol.site_id.extend(range(len(haz_sitecol)))

    def _read_no_exposure(self, haz_sitecol):
        oq = self.oqparam
        if oq.hazard_calculation_id:
            child = readinput.get_site_collection(oq, self.datastore.hdf5)
            check_child_sites(oq, child, self.datastore.parent)
            # associate the child sitecol (if any) to the parent sitecol
            # NB: this is tested in event_based case_27 and case_31
            assoc_dist = (oq.region_grid_spacing * 1.414
                          if oq.region_grid_spacing else ASSOC_DIST)
            # keep the sites of the parent close to the sites of the child
            # this is called by mosaic_for_ses/job_sites.csv
            if 'site_model' not in oq.inputs:
                child.assoc(haz_sitecol.array, assoc_dist, 'warn')
            self.sitecol = child
            self.datastore['sitecol'] = child
        else:  # base case
            self.sitecol = haz_sitecol
        if self.sitecol and oq.imtls:
            logging.info('Read N=%d hazard sites and L=%d hazard levels',
                         len(self.sitecol), oq.imtls.size)
        manysites = (oq.calculation_mode == 'event_based'
                     and oq.ground_motion_fields
                     and len(self.sitecol) > oq.max_sites_disagg)
        if manysites and not oq.minimum_magnitude:
            oq.raise_invalid('missing minimum_magnitude, suggested 5')
        if manysites and not oq.minimum_intensity:
            oq.raise_invalid('missing minimum_intensity, suggested .05')

    def _check_parent(self):
        # check the exposure and the time_event against the parent
        oq = self.oqparam
        parent = self.datastore.parent
        oq_hazard = datastore.get_oq(parent)
        if 'assetcol' in parent:
            check_time_event(oq, parent['assetcol'].occupancy_periods)
        elif oq.job_type == 'risk' and 'exposure' not in oq.inputs:
            raise ValueError('Missing exposure both in hazard and risk!'
                             f' [hc_id={oq.hazard_calculation_id}]')
        # None or avg in the hazard mean that all the times are stored
        if oq.time_event and oq_hazard.time_event not in (
                None, 'avg', oq.time_event):
            raise ValueError(
                'The risk configuration file has time_event=%s but the '
                'hazard was computed with time_event=%s' % (
                    oq.time_event, oq_hazard.time_event))

    def _map_taxonomies(self):
        # associate the assets to the risk functions
        oq = self.oqparam
        if self.assetcol is None:
            oq.raise_invalid('missing exposure')

        taxidx = self.assetcol.get_taxidx()
        # i.e. {'Concrete1': 1, 'Wood1': 2}
        tmap_df = readinput.taxonomy_mapping(oq, taxidx)
        self.crmodel.set_tmap(tmap_df, taxidx)
        risk_ids = set(tmap_df.risk_id)

        # check that we are covering all the taxonomies in the exposure
        # (exercised in EventBasedRiskTestCase::test_missing_taxonomy)
        missing = risk_ids - self.crmodel.riskids
        msg = f'tmap.risk_id {missing} not in the CompositeRiskModel'
        if self.crmodel and missing:
            # in scenario_damage/case_14 the fragility model contains
            # 'CR+PC/LDUAL/HBET:8.19/m ' with a trailing space while
            # tmap.risk_id is extracted from the exposure and has no space
            raise RuntimeError(msg)

        self.crmodel.check_risk_ids(oq.inputs)

        if len(self.crmodel.riskids) > len(risk_ids):
            logging.info(
                'Reducing risk model from %d to %d risk functions',
                len(self.crmodel.riskids), len(risk_ids))
            self.crmodel = self.crmodel.reduce(risk_ids)
            self.crmodel.tmap_df = tmap_df

    def _read_interdependencies(self):
        oq = self.oqparam
        self.interdep_df = readinput.get_interdependencies(oq)
        _check_interdependencies(
            self.interdep_df, oq.inputs['interdependencies'],
            self.crmodel.damage_states,
            self.datastore.parent['assetcol']['id'], self.assetcol['id'])

    # Prepare the hazard grid once and rebuild the selected rows from it.
    def _associate_site_model(self, station_sids):
        oq = self.oqparam
        sitecol = self.sitecol
        complete = sitecol.complete
        sm = readinput.get_site_model(oq, self.datastore.hdf5)
        if oq.impact:
            # The grid sites have no parameters yet.
            params = set(sm.dtype.names) | set(oq.req_site_params)
            for name in sorted(params):
                if name in site.site_param_dt:
                    complete.add_col(name, site.site_param_dt[name])
        if oq.prefer_global_site_params and not numpy.isnan(
                oq.reference_vs30_value):
            complete.set_global_params(oq, oq.req_site_params)
        else:
            dist = (oq.region_grid_spacing * 1.414
                    if oq.region_grid_spacing else ASSOC_DIST)
            # AELO may also associate distant parameters.
            mode = 'warn' if oq.region_grid_spacing or oq.siteid else 'strict'
            complete.assoc(sm, dist, mode, station_sids=station_sids)
        self.sitecol = sitecol.select_sids(sitecol.sids)

    # Override vs30, z1pt0 and z2pt5. A single value is set on the complete
    # site collection, keeping the site IDs; multiple values multiply all
    # the sites, also the ones with a vs30 from the site model, which get
    # new site IDs
    def _override_vs30(self):
        oq = self.oqparam
        sites = self.sitecol
        values = oq.override_vs30
        if len(values) == 1:
            updated = sites.complete
            updated.add_col('vs30', site.site_param_dt['vs30'])
            updated.array['vs30'] = values[0]
        elif 'gmfs' in oq.inputs:
            raise InvalidFile('GMFs from files can only use a single '
                              'override_vs30 value')
        else:
            # tested in classical/case_08 and classical/case_38
            updated = sites.multiply(values)
        if 'z1pt0' in updated.names:
            updated.calculate_z1pt0()
        if 'z2pt5' in updated.names:
            updated.calculate_z2pt5()
        self.sitecol = (updated.select_sids(sites.sids) if len(values) == 1
                        else updated)

    def _read_site_params(self):
        # set the site parameters and store the final site collection
        oq = self.oqparam
        station_sids = set()
        if 'station_data' in oq.inputs:
            logging.info('Reading station data from %s',
                         oq.inputs['station_data'])
            # NB: get_station_data is extending the complete sitecol
            # which then is associated to the site parameters below
            station_data, oq.observed_imts = readinput.get_station_data(
                oq, self.sitecol, duplicates_strategy='avg')
            self.datastore.create_df('station_data', station_data)
            if hasattr(station_data, 'site_id'):
                station_sids = set(station_data['site_id'].values)

        if self.sitecol:
            if 'site_model' in oq.inputs or oq.impact:
                self._associate_site_model(station_sids)

            if oq.override_vs30:
                self._override_vs30()
                # the copies of each site must have unique custom_site_id
                self.sitecol.check_custom_site_id()

            # NaN check on core params after final site-model association:
            # catches silent zero hazard from missing z1pt4 and similar
            self.sitecol.check_nan(
                [p for p in site.CORE_SITE_PARAMS
                 if p in oq.req_site_params])
            # check the site parameters are in the range of the GSIMs
            gsims = readinput.get_gsim_lt(oq).values.values()
            check_sites(sum(gsims, []), self.sitecol)

            self.datastore['sitecol'] = self.sitecol
