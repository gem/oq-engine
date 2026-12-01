# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2012-2026 GEM Foundation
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
Module :mod:`openquake.hazardlib.site` defines :class:`Site`.
"""

import logging
import numpy
import pandas
try:
    from h3.api.numpy_int import latlng_to_cell, cell_to_latlng
except ImportError:  # old version
    from h3.api.numpy_int import (
        geo_to_h3 as latlng_to_cell, h3_to_geo as cell_to_latlng)
from scipy.spatial import KDTree, distance
from shapely import geometry
from openquake.baselib import hdf5, general
from openquake.baselib.general import not_equal, get_duplicates, cached_property
from openquake.hazardlib.geo.utils import (
    fix_lon, cross_idl, _GeographicObjects, geohash, geohash3, CODE32,
    spherical_to_cartesian, get_middle_point, geolocate)
from openquake.hazardlib.geo.geodetic import npoints_towards
from openquake.hazardlib.geo.mesh import Mesh
from openquake.hazardlib.geo.boundaries import read_countries_df

TWO32 = 2 ** 32
U32 = numpy.uint32
F32 = numpy.float32
F64 = numpy.float64
ampcode_dt = (numpy.bytes_, 4)
param = dict(
    vs30measured='reference_vs30_type',
    vs30='reference_vs30_value',
    z1pt0='reference_depth_to_1pt0km_per_sec',
    z2pt5='reference_depth_to_2pt5km_per_sec',
    z1pt4='reference_depth_to_1pt4km_per_sec',
    region='region',
    xvf='xvf')

#: Core site parameters whose NaN values would silently produce NaN
#: hazard; lon/lat included because valid.coordinates accepts 'nan'
CORE_SITE_PARAMS = ('lon', 'lat', 'vs30', 'z1pt0', 'z2pt5', 'z1pt4')

# Site params that should not be rejected if zero
PERMIT_ZERO_SITE_PARAMS = ('ch_ampl', 'ch_phis2s', 'ch_phiss')


def get_countries(lons, lats):
    """
    :returns: array of 3-letter country codes
    """
    geom_df = read_countries_df()
    lonlats = numpy.zeros((len(lons), 2), numpy.float32)
    lonlats[:, 0] = lons
    lonlats[:, 1] = lats
    return geolocate(lonlats, geom_df)


# TODO: equivalents of calculate_z1pt0 and calculate_z2pt5
# are inside some GSIM implementations, we should avoid duplication
def calculate_z1pt0(vs30, country):
    '''
    Reads an array of vs30 values (in m/s) and returns the depth to
    the 1.0 km/s velocity horizon (in m)
    Ref: Chiou, B. S.-J. and Youngs, R. R., 2014. 'Update of the
    Chiou and Youngs NGA model for the average horizontal component
    of peak ground motion and response spectra.' Earthquake Spectra,
    30(3), pp.1117–1153.
    :param vs30: the shear wave velocity (in m/s) at a depth of 30m
    :param country: country as defined by geoBoundariesCGAZ_ADM0.gpkg

    '''
    z1pt0 = numpy.zeros(len(vs30))
    df = pandas.DataFrame({'codes': country})
    idx_glo = df.loc[df.codes != 'JPN'].index.values
    idx_jpn = df.loc[df.codes == 'JPN'].index.values

    c1_glo = 571 ** 4.
    c2_glo = 1360.0 ** 4.
    z1pt0[idx_glo] = numpy.exp((-7.15 / 4.0) * numpy.log(
        (vs30[idx_glo] ** 4 + c1_glo) / (c2_glo + c1_glo)))

    c1_jpn = 412 ** 2.
    c2_jpn = 1360.0 ** 2.
    z1pt0[idx_jpn] = numpy.exp((-5.23 / 2.0) * numpy.log(
        (vs30[idx_jpn] ** 2 + c1_jpn) / (c2_jpn + c1_jpn)))

    return z1pt0


def calculate_z2pt5(vs30, country):
    '''
    Reads an array of vs30 values (in m/s) and returns the depth
    to the 2.5 km/s velocity horizon (in km)
    Ref: Campbell, K.W. & Bozorgnia, Y., 2014.
    'NGA-West2 ground motion model for the average horizontal components of
    PGA, PGV, and 5pct damped linear acceleration response spectra.'
    Earthquake Spectra, 30(3), pp.1087–1114.

    :param vs30: the shear wave velocity (in m/s) at a depth of 30 m
    :param country: country as defined by geoBoundariesCGAZ_ADM0.gpkg

    '''
    z2pt5 = numpy.zeros(len(vs30))
    df = pandas.DataFrame({'codes': country})
    idx_glo = df.loc[df.codes != 'JPN'].index.values
    idx_jpn = df.loc[df.codes == 'JPN'].index.values

    c1_glo = 7.089
    c2_glo = -1.144
    z2pt5[idx_glo] = numpy.exp(c1_glo + numpy.log(vs30[idx_glo]) * c2_glo)

    c1_jpn = 5.359
    c2_jpn = -1.102
    z2pt5[idx_jpn] = numpy.exp(c1_jpn + c2_jpn * numpy.log(vs30[idx_jpn]))

    return z2pt5


def rnd5(lons):
    return numpy.round(lons, 5)


class TileGetter:
    """
    Select one tile while keeping the original site IDs.
    """
    def __init__(self, tileno, ntiles):
        self.tileno = tileno
        self.ntiles = ntiles

    def get_tile_size(self, complete):
        """
        :returns: how many sites per tile (at max)
        """
        return int(numpy.ceil(len(complete) / self.ntiles))

    def __call__(self, sites, ilabel=None):
        if self.ntiles == 1 and ilabel is None:
            return sites
        mask = sites.sids % self.ntiles == self.tileno
        if ilabel is not None:
            mask &= sites['ilabel'] == ilabel
        return sites.filtered(numpy.flatnonzero(mask))

    def __repr__(self):
        return  '<%s %d of %d>' % (self.__class__.__name__,
                                   self.tileno, self.ntiles)


class Site(object):
    """
    Site object represents a geographical location defined by its position
    as well as its soil characteristics.

    :param location:
        Instance of :class:`~openquake.hazardlib.geo.point.Point` representing
        where the site is located.
    :param vs30:
        Average shear wave velocity in the top 30 m, in m/s.
    :param z1pt0:
        Vertical distance from earth surface to the layer where seismic waves
        start to propagate with a speed above 1.0 km/sec, in meters.
    :param z2pt5:
        Vertical distance from earth surface to the layer where seismic waves
        start to propagate with a speed above 2.5 km/sec, in km.

    :raises ValueError:
        If ``vs30`` is zero or negative
        OR
        ``z1pt0`` or ``z2pt5`` is zero, or negative AND not -999 (a value of
        -999 informs basin param using GMMs to estimate values for such sites
        with median value from GMM's own vs30 to z1pt0 or z2pt5 relationship).

    .. note::

        :class:`Sites <Site>` are pickleable
    """
    # the site ID; the sites of a SiteCollection get their real ID when
    # iterating, while a site built by hand is the first site
    id = 0

    def __init__(self, location, vs30=numpy.nan,
                 z1pt0=numpy.nan, z2pt5=numpy.nan, **extras):
        if not numpy.isnan(vs30) and vs30 <= 0:
            raise ValueError('vs30 must be positive')
        if not numpy.isnan(z1pt0) and z1pt0 <= 0 and z1pt0 != -999:
            raise ValueError('z1pt0 must be positive or set to -999')
        if not numpy.isnan(z2pt5) and z2pt5 <= 0 and z2pt5 != -999:
            raise ValueError('z2pt5 must be positive or set to -999')

        self.location = location
        self.vs30 = vs30
        self.z1pt0 = z1pt0
        self.z2pt5 = z2pt5
        for param, val in extras.items():
            assert param in site_param_dt, param
            setattr(self, param, val)

    def __str__(self):
        """
        >>> import openquake.hazardlib
        >>> loc = openquake.hazardlib.geo.point.Point(1, 2, 3)
        >>> str(Site(loc, 760.0, 100.0, 5.0))
        '<Location=<Latitude=2.000000, Longitude=1.000000, Depth=3.0000>, \
Vs30=760.0000, Depth1.0km=100.0000, Depth2.5km=5.0000>'
        """
        return (
            "<Location=%s, Vs30=%.4f, Depth1.0km=%.4f, "
            "Depth2.5km=%.4f>") % (
            self.location, self.vs30, self.z1pt0, self.z2pt5)

    def __hash__(self):
        return hash((self.location.x, self.location.y))

    def __eq__(self, other):
        return (self.location.x, self.location.y) == (
            other.location.x, other.location.y)

    def __repr__(self):
        """
        >>> import openquake.hazardlib
        >>> loc = openquake.hazardlib.geo.point.Point(1, 2, 3)
        >>> site = Site(loc, 760.0, 100.0, 5.0)
        >>> str(site) == repr(site)
        True
        """
        return self.__str__()


def _extract(array_or_float, indices):
    try:  # if array
        return array_or_float[indices]
    except TypeError:  # if float
        return array_or_float


# dtype of each valid site parameter
site_param_dt = {
    'sids': numpy.uint32,
    'lon': numpy.float64,
    'lat': numpy.float64,
    'depth': numpy.float64,
    'vs30': numpy.float64,
    'kappa0': numpy.float64,
    'vs30measured': bool,
    'z1pt0': numpy.float64,
    'z2pt5': numpy.float64,
    'z_sed': numpy.float64,
    'siteclass': (numpy.bytes_, 1),
    'ilabel': numpy.uint8,
    'geohash': (numpy.bytes_, 6),
    'z1pt4': numpy.float64,
    'backarc': numpy.uint8,  # 0=forearc,1=backarc,2=alongarc
    'xvf': numpy.float64,
    'soiltype': numpy.uint32,
    'bas': bool,

    # Parameters for site amplification
    'ampcode': ampcode_dt,
    'ec8': (numpy.bytes_, 1),
    'ec8_p18': (numpy.bytes_, 2),
    'h800': numpy.float64,
    'geology': (numpy.bytes_, 20),
    'amplfactor': numpy.float64,
    'ch_ampl02': numpy.float64,
    'ch_ampl03': numpy.float64,
    'ch_ampl04': numpy.float64,
    'ch_ampl06': numpy.float64,
    'ch_phis2s02': numpy.float64,
    'ch_phis2s03': numpy.float64,
    'ch_phis2s04': numpy.float64,
    'ch_phis2s06': numpy.float64,
    'ch_phiss02': numpy.float64,
    'ch_phiss03': numpy.float64,
    'ch_phiss04': numpy.float64,
    'ch_phiss06': numpy.float64,
    'f0': numpy.float64,
    # Fundamental period and and amplitude of HVRSR spectra
    'THV': numpy.float64,
    'PHV': numpy.float64,

    # parameters for secondary perils
    'friction_mid': numpy.float64,
    'cohesion_mid': numpy.float64,
    'saturation': numpy.float64,
    'dry_density': numpy.float64,
    'Fs': numpy.float64,
    'crit_accel': numpy.float64,
    'unit': (numpy.bytes_, 5),
    'liq_susc_cat': (numpy.bytes_, 2),
    'dw': numpy.float64,
    'yield_acceleration': numpy.float64,
    'slope': numpy.float64,
    'relief': numpy.float64,
    'gwd': numpy.float64,
    'cti': numpy.float64,
    'dc': numpy.float64,
    'dr': numpy.float64,
    'dwb': numpy.float64,
    'zwb': numpy.float64,
    'tri': numpy.float64,
    'hwater': numpy.float64,
    'precip': numpy.float64,
    'lithology': (numpy.bytes_, 2),
    'landcover': (numpy.float64),
    'hratio': (numpy.float64),
    'tslope': (numpy.float64),
    'slab_thickness': (numpy.float64),

    # parameters for YoudEtAl2002
    'freeface_ratio': numpy.float64,
    'T_15': numpy.float64,
    'D50_15': numpy.float64,
    'F_15': numpy.float64,
    'T_eq': numpy.float64,

    # other parameters
    'custom_site_id': (numpy.bytes_, 8),
    'region': numpy.uint32, # K20 ESHM20 residual attenuation region
    'in_cshm': bool,  # used in mcverry
    'is_aftershock': bool, # Flag for some GMMs with aftershock terms to use them
    'crjb': numpy.float64  # Used in ASK14 GMM's aftershock term
}


def add(string, suffix, maxlen):
    """
    Add a suffix to a string staying within the maxlen limit

    >>> add('pippo', ':xxx', 8)
    'pippo:xx'
    >>> add('pippo', ':x', 8)
    'pippo:x'
    """
    n = len(string)
    assert n < maxlen, string
    assert len(suffix) <= maxlen, suffix
    return string + suffix[:maxlen-n]


class SiteCollection(object):
    """\
    A collection of :class:`sites <Site>`.

    Instances of this class are intended to represent a large collection
    of sites in a most efficient way in terms of memory usage. The most
    common usage is to instantiate it as `SiteCollection.from_points`, by
    passing the set of required parameters, which must be a subset of the
    following parameters:

%s

    In a complete collection, each site ID is its row position. A
    filtered collection keeps those IDs and a reference to the complete
    collection, which can also contain sites without assets and stations.
    Use `filtered` for row positions, `select_sids` for site IDs, and
    `reindexed` to start a new set of IDs. Any data keyed by the old IDs
    must be remapped when reindexing.

    .. note::

        If a :class:`SiteCollection` is created from sites containing only
        lon and lat, iterating over the collection will yield
        :class:`Sites <Site>` with a reference depth of 0.0 (the sea level).
        Otherwise, it is possible to model the sites on a realistic
        topographic surface by specifying the `depth` of each site.

    :param sites:
        A list of instances of :class:`Site` class.
    """ % '\n'.join('    - %s: %s' % item
                    for item in sorted(site_param_dt.items())
                    if item[0] not in ('lon', 'lat'))
    req_site_params = ()

    @classmethod
    def from_(cls, array):
        """
        Build a site collection from a site model array
        """
        self = object.__new__(cls)
        self.array = array
        self.complete = self
        return self

    @classmethod
    def from_usgs_shakemap(cls, shakemap_array):
        """
        Build a site collection from a shakemap array
        """
        self = object.__new__(cls)
        self.complete = self
        n = len(shakemap_array)
        dtype = numpy.dtype([(p, site_param_dt[p])
                             for p in 'sids lon lat depth vs30'.split()])
        self.array = arr = numpy.zeros(n, dtype)
        arr['sids'] = numpy.arange(n, dtype=numpy.uint32)
        arr['lon'] = shakemap_array['lon']
        arr['lat'] = shakemap_array['lat']
        arr['depth'] = numpy.zeros(n)
        arr['vs30'] = shakemap_array['vs30']
        return self

    @classmethod  # this is the method used by the engine
    def from_points(cls, lons, lats, depths=None, sitemodel=None,
                    req_site_params=()):
        """
        Build the site collection from

        :param lons:
            a sequence of longitudes
        :param lats:
            a sequence of latitudes
        :param depths:
            a sequence of depths (or None)
        :param sitemodel:
            None or an object containing site parameters as attributes
        :param req_site_params:
            a sequence of required site parameters, possibly empty
        """
        assert len(lons) < TWO32, len(lons)
        if depths is None:
            depths = numpy.zeros(len(lons))
        assert len(lons) == len(lats) == len(depths), (len(lons), len(lats),
                                                       len(depths))
        self = object.__new__(cls)
        self.complete = self
        self.req_site_params = req_site_params
        req = ['sids', 'lon', 'lat', 'depth'] + sorted(
            par for par in req_site_params if par not in ('lon', 'lat'))
        if 'vs30' in req and 'vs30measured' not in req:
            req.append('vs30measured')
        dtype = numpy.dtype([(p, site_param_dt[p]) for p in req])
        self.array = arr = numpy.zeros(len(lons), dtype)
        arr['sids'] = numpy.arange(len(lons), dtype=numpy.uint32)
        arr['lon'] = fix_lon(numpy.array(lons))
        arr['lat'] = numpy.array(lats)
        arr['depth'] = numpy.array(depths)
        if sitemodel is None:
            pass
        elif hasattr(sitemodel, 'reference_vs30_value'):
            self.set_global_params(sitemodel, req_site_params)
        else:
            if hasattr(sitemodel, 'dtype'):
                names = set(sitemodel.dtype.names)
                sm = sitemodel
            else:
                sm = vars(sitemodel)
                names = set(sm) & set(req_site_params)
            for name in names:
                if name not in ('lon', 'lat'):
                    self._set(name, sm[name])
        dupl = get_duplicates(self.array, 'lon', 'lat')
        if dupl:
            # raise a decent error message displaying only the first 9
            # duplicates (there could be millions)
            n = len(dupl)
            dots = ' ...' if n > 9 else ''
            items = []
            for (x, y), _ in list(dupl.items())[:9]:
                items.append('%.5f %.5f' % (x, y))
            raise ValueError('There are %d duplicate sites %s%s' %
                             (n, ', '.join(items), dots))
        return self

    @classmethod
    def from_planar(cls, rup, point='TC', toward_azimuth=90,
                    direction='positive', hdist=100, step=5.,
                    req_site_params=()):
        """
        :param rup: a rupture built with `rupture.get_planar`
        :return: a :class:`openquake.hazardlib.site.SiteCollection` instance
        """
        sfc = rup.surface
        if point == 'TC':
            pnt = sfc.get_top_edge_centroid()
            lon, lat = pnt.x, pnt.y
        elif point == 'BC':
            lon, lat = get_middle_point(
                sfc.corner_lons[2], sfc.corner_lats[2],
                sfc.corner_lons[3], sfc.corner_lats[3])
        else:
            idx = {'TL': 0, 'TR': 1, 'BR': 2, 'BL': 3}[point]
            lon = sfc.corner_lons[idx]
            lat = sfc.corner_lats[idx]
        depth = 0
        vdist = 0
        npoints = hdist / step
        strike = rup.surface.strike

        pointsp = []
        pointsn = []
        if direction in ['positive', 'both']:
            azi = (strike + toward_azimuth) % 360
            pointsp = npoints_towards(
                lon, lat, depth, azi, hdist, vdist, npoints)

        if direction in ['negative', 'both']:
            idx = 0 if direction == 'negative' else 1
            azi = (strike + toward_azimuth + 180) % 360
            pointsn = npoints_towards(
                lon, lat, depth, azi, hdist, vdist, npoints)

        if len(pointsn):
            lons = reversed(pointsn[0][idx:])
            lats = reversed(pointsn[1][idx:])
        else:
            lons = pointsp[0]
            lats = pointsp[1]
        return cls.from_points(lons, lats, None, rup, req_site_params)

    def _set(self, param, value):
        self.add_col(param, site_param_dt[param])
        self.array[param] = value

    xyz = Mesh.xyz

    def set_global_params(self, oq, req_site_params=('z1pt0', 'z2pt5')):
        """
        Set the global site parameters (i.e. those specifiable in the job
        file as reference values).
        """
        self._set('vs30', oq.reference_vs30_value)
        self._set('vs30measured',
                  oq.reference_vs30_type == 'measured')
        if 'z1pt0' in req_site_params:
            self._set('z1pt0', oq.reference_depth_to_1pt0km_per_sec)
        if 'z2pt5' in req_site_params:
            self._set('z2pt5', oq.reference_depth_to_2pt5km_per_sec)
        if 'z1pt4' in req_site_params:
            self._set('z1pt4', oq.reference_depth_to_1pt4km_per_sec)

    def filtered(self, indices):
        """
        :param indices:
           row positions in this collection
        :returns:
           a SiteCollection with the requested rows in the given order
        """
        if indices is None:
            return self
        if len(indices) == len(self):
            idx = numpy.asarray(indices)
            if idx.dtype.kind in 'iu' and numpy.array_equal(
                    idx, numpy.arange(len(self))):
                return self
        new = object.__new__(self.__class__)
        new.array = self.array[indices]
        new.complete = self.complete
        return new

    def select_sids(self, sids):
        """
        Select site IDs from the complete collection in the requested order.
        """
        return self.complete.filtered(sids)

    def reindexed(self):
        """
        Return a complete copy with IDs assigned in the current row order.
        """
        new = self.from_(self.array.copy())
        new.req_site_params = self.req_site_params
        new.make_complete()
        return new

    # tested in classical/case_38
    def multiply(self, vs30s,
                 soil_classes=numpy.array(
                     [b'E', b'DE', b'D', b'CD', b'C', b'BC', b'B', b'A']),
                 soil_values=F64([152, 213, 305, 442, 640, 914, 1500])):
        """
        Multiply a site collection with the given vs30 values.
        NB: if there are multiple values the sites with vs30 = -999. are
        multiplied, otherwise the given value is applied to all sites.
        """
        classes = general.find_among(soil_classes, soil_values, vs30s)
        n = len(vs30s)
        N = len(self)
        dt = self.array.dtype
        names = list(dt.names)
        try:
            dt['custom_site_id']
        except KeyError:
            new_csi = True  # not already there
            dt = [('custom_site_id', site_param_dt['custom_site_id'])] + [
                (n, dt[n]) for n in names]
            names.insert(0, 'custom_site_id')
        else:
            new_csi = False
        ok = self['vs30'] == -999.
        sites_to_multiply = ok.sum()
        tot = sites_to_multiply * n + (N - sites_to_multiply)
        array = numpy.empty(tot, dt)
        j = 0
        multi_vs30 = len(vs30s) > 1
        for i, orig_rec in enumerate(self.array):
            if multi_vs30 and not ok[i]:  # do not multiply
                rec = array[j]
                for name in names:
                    if name == 'custom_site_id':
                        rec[name] = (f'{j}'.encode('ascii') if new_csi
                                     else orig_rec[name])
                    else:
                        rec[name] = orig_rec[name]
                j += 1
                continue
            # else override the vs30
            for cl, vs30 in zip(classes, vs30s):
                rec = array[j]
                for name in names:
                    if name == 'custom_site_id' and new_csi:
                        # tested in classical/case_08
                        csi = f'{i}'.encode('ascii')
                        rec[name] = add(csi[:5], b':' + cl, 8)
                    elif name == 'custom_site_id':
                        # tested in classical/case_38
                        rec[name] = add(orig_rec[name][:5], b':' + cl, 8)
                    elif name == 'vs30':
                        rec[name] = vs30
                    else:
                        rec[name] = orig_rec[name]
                j += 1
        new = self.from_(array)
        new.make_complete()
        return new

    def get_around(self, lon, lat, digits=5):
        """
        :returns: the submesh around lon, lat with the given precision
        """
        out = []
        lons = numpy.round(self.lons, digits)
        lats = numpy.round(self.lats, digits)
        for i, (lo, la) in enumerate(zip(lons, lats)):
            if lo == lon and la == lat:
                out.append(i)
        return self[out]

    def reduce(self, nsites):
        """
        :returns: a filtered SiteCollection with at most nsites sites
                  evenly spread over the region, obtained by taking every
                  n-th site in geohash order, with n = ceil(N / nsites)
        """
        n = int(numpy.ceil(len(self) / nsites))
        if n <= 1:
            return self
        idx = numpy.sort(numpy.argsort(self.geohash(8))[::n])
        return self.filtered(idx)

    def add_col(self, colname, dtype, values=None):
        """
        Add a column to the underlying array (if not already there)
        """
        names = self.array.dtype.names
        if colname in names:
            return 0
        dtlist = [(name, self.array.dtype[name]) for name in names]
        dtlist.append((colname, dtype))
        arr = numpy.zeros(len(self), dtlist)
        for name in names:
            arr[name] = self.array[name]
        if values is not None:
            arr[colname] = values
        self.array = arr
        return 1

    def ensure_custom_site_id(self, size):
        """
        Add a custom_site_id if not present
        """
        if 'custom_site_id' not in self.array.dtype.names:
            gh = self.geohash(size)
            if len(numpy.unique(gh)) < len(gh):
                logging.error('geohashes are not unique')
            self.add_col('custom_site_id', f'S{size}', gh)

    def make_complete(self):
        """
        Turns the site collection into a complete one, if needed
        """
        # reset the site indices from 0 to N-1 and set self.complete to self
        self.array['sids'] = numpy.arange(len(self), dtype=numpy.uint32)
        self.complete = self

    def check(self):
        """
        Check the invariants of the site collection, raising a ValueError
        listing the violated ones:

        1. the complete site collection has site IDs 0..N-1, so that a
           site ID is a position in the complete site collection;
        2. a filtered site collection is a subset of the complete one,
           i.e. its array is equal to complete.array[sids].
        """
        complete = self.complete
        N = len(complete)
        errors = []
        if (complete.sids != numpy.arange(N)).any():
            errors.append('rule 1: the complete site collection has site '
                          'IDs not in the form 0..N-1')
        if self is not complete:
            errors.extend(self._subset_errors(complete))
        if errors:
            raise ValueError('SiteCollection invariant: %s, %s' % (
                self, '; '.join(errors)))

    # errors found when comparing a filtered site collection with the
    # complete site collection, used by .check
    def _subset_errors(self, complete):
        sids = self.sids
        if len(numpy.unique(sids)) < len(sids):
            return ['rule 2: duplicated site IDs']
        if len(sids) and sids.max() >= len(complete):
            return ['rule 2: site IDs outside the complete site collection']
        errors = []
        names = self.array.dtype.names
        cnames = complete.array.dtype.names
        missing = [n for n in names if n not in cnames]
        if missing:
            errors.append('rule 2: missing %s in the complete site '
                          'collection' % missing)
        carray = complete.array[sids]
        if not (numpy.array_equal(self.lons, carray['lon']) and
                numpy.array_equal(self.lats, carray['lat'])):
            errors.append('rule 2: different lon, lat')
        different = []
        for name in names:
            if name in ('sids', 'lon', 'lat') or name not in cnames:
                continue
            arr, carr = self.array[name], carray[name]
            nan = arr.dtype.kind == 'f'
            if not numpy.array_equal(arr, carr, equal_nan=nan):
                different.append(name)
        if different:
            errors.append('rule 2: different %s' % different)
        return errors

    def one(self):
        """
        :returns: a SiteCollection with a site of the minimal vs30
        """
        if 'vs30' in self.array.dtype.names:
            idx = self.array['vs30'].argmin()
        else:
            idx = 0
        return self.filtered([idx])

    # used in preclassical
    def get_cdist(self, rec_or_loc):
        """
        :param rec_or_loc: a record with field 'hypo' or a Point instance
        :returns: array of N euclidean distances from rec['hypo']
        """
        try:
            lon, lat, dep = rec_or_loc['hypo']
        except TypeError:
            lon, lat, dep = rec_or_loc.x, rec_or_loc.y, rec_or_loc.z
        xyz = spherical_to_cartesian(lon, lat, dep).reshape(1, 3)
        return distance.cdist(self.xyz, xyz)[:, 0]

    def __init__(self, sites):
        """
        Build a complete SiteCollection from a list of Site objects
        """
        extra = [(p, site_param_dt[p]) for p in sorted(vars(sites[0]))
                 if p in site_param_dt and p != 'depth']
        dtlist = [(p, site_param_dt[p])
                  for p in ('sids', 'lon', 'lat', 'depth')] + extra
        self.array = arr = numpy.zeros(len(sites), dtlist)
        # a complete collection has site IDs 0..N-1, whatever the site.id
        arr['sids'] = numpy.arange(len(sites))
        self.complete = self
        for i, site in enumerate(sites):
            arr['lon'][i] = site.location.longitude
            arr['lat'][i] = site.location.latitude
            arr['depth'][i] = site.location.depth
            for p, dt in extra:
                arr[p][i] = getattr(site, p)

        # NB: in test_correlation.py we define a SiteCollection with
        # non-unique sites, so we cannot do an
        # assert len(numpy.unique(self[['lon', 'lat']])) == len(self)

    def __eq__(self, other):
        return not self.__ne__(other)

    def __ne__(self, other):
        return not_equal(self.array, other.array)

    def __toh5__(self):
        self.check()  # every stored site collection must be consistent
        # a filtered collection is stored as its complete collection plus
        # the IDs of the active sites, so that no site is stored twice
        complete = self.complete
        names = complete.array.dtype.names
        dic = {n: complete.array[n] for n in names}
        if self is not complete:
            dic['active'] = self.sids
        return dic, {'__pdcolumns__': ' '.join(names)}

    def __fromh5__(self, dic, attrs):
        params = attrs['__pdcolumns__'].split()
        dtype = numpy.dtype([(p, site_param_dt[p]) for p in params])
        array = numpy.zeros(len(dic['sids']), dtype)
        for p in params:
            array[p] = dic[p][()]
        if 'active' in dic:  # filtered collection
            self.array = array[dic['active'][()]]
            self.complete = self.__class__.from_(array)
        else:
            self.array = array
            self.complete = self

    @property
    def names(self):
        """
        :returns: .array.dtype.names
        """
        return self.array.dtype.names

    @property
    def mesh(self):
        """
        :return: a mesh with the given lons, lats, and depths
        """
        return Mesh(self['lon'], self['lat'], self['depth'])

    def at_sea_level(self):
        """True if all depths are zero"""
        return (self.depths == 0).all()

    # used in the engine
    def split_max(self, max_sites):
        """
        Split a SiteCollection into SiteCollection instances
        """
        return self.split(numpy.ceil(len(self) / max_sites))

    def split(self, ntiles, minsize=1):
        """
        :param ntiles: number of tiles to generate (ceiled if float)
        :returns: self if there are <=1 tiles, otherwise the tiles
        """
        maxtiles = numpy.ceil(len(self) / minsize)
        ntiles = min(numpy.ceil(ntiles), maxtiles)
        return [TileGetter(i, ntiles) for i in range(int(ntiles))]

    def split_in_tiles(self, hint):
        """
        Split a SiteCollection into at most `hint` tiles, assigning the site
        IDs round-robin (sids % hint), so that the sites of a tile are not
        contiguous in space; the empty tiles are dropped
        """
        if hint <= 1:
            return [self]
        elif hint > len(self):
            hint = len(self)
        # a single stable sort by tile number instead of a pass per tile
        tilenos = self.sids % hint
        sids = self.sids[numpy.argsort(tilenos, kind='stable')]
        counts = numpy.bincount(tilenos, minlength=hint)
        tiles = []
        for tsids in numpy.split(sids, numpy.cumsum(counts)[:-1]):
            if len(tsids):
                sc = SiteCollection.__new__(SiteCollection)
                sc.array = self.complete.array[tsids]
                sc.complete = self.complete
                tiles.append(sc)
        return tiles

    def split_by_gh3(self):
        """
        Split a SiteCollection into a set of tiles with the same geohash3
        """
        gh3s = geohash3(self.lons, self.lats)
        gb = pandas.DataFrame(dict(sid=self.sids, gh3=gh3s)).groupby('gh3')
        tiles = []
        for gh3, df in gb:
            sc = SiteCollection.__new__(SiteCollection)
            sc.array = self.complete.array[df.sid]
            sc.complete = self.complete
            sc.gh3 = gh3
            tiles.append(sc)
        return tiles

    def count_close(self, location, distance):
        """
        :param location: a Point, a record with 'hypo', or a Mesh
        :param distance: a distance in km
        :returns: the number of sites within the distance from the location,
                  or an array of counts for a Mesh, in flattened mesh order

        NB: mesh queries are vectorized and reuse a KDTree, so they are much
        faster than calling SourceFilter.close_sids on many point sources.
        """
        if not isinstance(location, Mesh):
            return numpy.less_equal(self.get_cdist(location), distance).sum()
        if distance < 0:
            return numpy.zeros(location.lons.size, dtype=int)
        if not hasattr(self, 'kdt'):
            self.kdt = KDTree(self.xyz)
        return self.kdt.query_ball_point(location.xyz, distance,
                                         return_length=True)

    def __iter__(self):
        """
        Iterate through all :class:`sites <Site>` in the collection, yielding
        one at a time.
        """
        params = self.array.dtype.names[4:]  # except sids, lons, lats, depths
        sids = self.sids
        for i, location in enumerate(self.mesh):
            kw = {p: self.array[i][p] for p in params}
            s = Site(location, **kw)
            s.id = sids[i]
            yield s

    def filter(self, mask):
        """
        Create a SiteCollection with only a subset of sites.

        :param mask:
            Numpy array of boolean values of the same length as the site
            collection. ``True`` values should indicate that site with that
            index should be included into the filtered collection.
        :returns:
            A new :class:`SiteCollection` instance, unless all the
            values in ``mask`` are ``True``, in which case this site collection
            is returned, or if all the values in ``mask`` are ``False``,
            in which case method returns ``None``. New collection has data
            of only those sites that were marked for inclusion in the mask.
        """
        assert len(mask) == len(self), (len(mask), len(self))
        if mask.all():
            # all sites satisfy the filter, return
            # this collection unchanged
            return self
        if not mask.any():
            # no sites pass the filter, return None
            return None
        # extract indices of Trues from the mask
        indices, = mask.nonzero()
        return self.filtered(indices)

    def assoc(self, site_model, assoc_dist, mode, ignore=(),
              station_sids=None):
        """
        Associate the `site_model` parameters to the sites. A site more
        distant than `assoc_dist` from the site model raises an error in
        'strict' mode (unless it is a station) while in 'warn' mode it gets
        the closest parameters anyway and a warning is logged.

        :param station_sids:
            set of site ids that should bypass 'strict' distance checks
        :returns: the site model array reduced to the hazard sites
        """
        # NB: self != self.complete in the impact tests with stations
        m1, m2 = site_model[['lon', 'lat']], self[['lon', 'lat']]
        if len(m1) != len(m2) or (m1 != m2).any():  # associate
            _sitecol, site_model, _discarded = _GeographicObjects(
                site_model).assoc(self, assoc_dist, mode,
                                  station_sids=station_sids)
        ok = set(self.array.dtype.names) & set(site_model.dtype.names) - set(
            ignore) - {'lon', 'lat', 'depth', 'custom_site_id', 'sids'}
        for name in ok:
            self._set(name, site_model[name])

        # sanity check
        for param in self.req_site_params:
            if param in ignore:
                continue
            if param.startswith(PERMIT_ZERO_SITE_PARAMS):
                continue # Some are permitted e.g. swiss 2026 site spec amp params
            dt = site_param_dt[param]
            if dt is numpy.float64 and (self.array[param] == 0.).all():
                raise ValueError('The site parameter %s is always zero: please'
                                 ' check the site model' % param)
        return site_model

    def within(self, region):
        """
        :param region: a shapely polygon
        :returns: a filtered SiteCollection of sites within the region
        """
        mask = numpy.array([
            geometry.Point(rec['lon'], rec['lat']).within(region)
            for rec in self.array])
        return self.filter(mask)

    def within_bbox(self, bbox):
        """
        :param bbox:
            a quartet (min_lon, min_lat, max_lon, max_lat)
        :returns:
            site IDs within the bounding box

        NB: if the bounding box crosses the IDL, do not filter.       
        """
        # This is the only sane approach across the IDL, since sometimes
        # we want to take the greater arc (for the Oceans) and sometimes
        # the smaller arc (for Alaska). Disabling the prefiltering means a
        # slight performance penalty but not errors, since the real filtering
        # will kick off next and do the right thing in the engine.
        min_lon, min_lat, max_lon, max_lat = bbox
        if cross_idl(min_lon, max_lon):
            return self.sids
        lons, lats = self.lons, self.lats
        mask = ((min_lon < lons) & (lons < max_lon) &
                (min_lat < lats) & (lats < max_lat))
        ok, = mask.nonzero()
        return self.sids[ok]

    def extend(self, lons, lats):
        """
        Extend the site collection to additional (and different) points.
        Used for station_data in conditioned GMFs.
        """
        assert len(lons) == len(lats), (len(lons), len(lats))
        complete = self.complete
        orig = set(zip(rnd5(complete.lons), rnd5(complete.lats)))
        new = set(zip(rnd5(lons), rnd5(lats))) - orig
        if not new:
            return self
        lons, lats = zip(*sorted(new))
        N1 = len(complete)
        N2 = len(new)
        array = numpy.zeros(N1 + N2, complete.array.dtype)
        array[:N1] = complete.array
        array[N1:]['sids'] = numpy.arange(N1, N1+N2)
        array[N1:]['lon'] = lons
        array[N1:]['lat'] = lats
        complete.array = array

    @cached_property
    def countries(self):
        """
        Return the countries for each site in the SiteCollection.
        The boundaries of the countries are defined as in the file
        geoBoundariesCGAZ_ADM0.gpkg
        """
        return get_countries(self.lons, self.lats)

    def by_country(self):
        """
        Returns a table with the number of sites per country.
        """
        uni, cnt = numpy.unique(self.countries, return_counts=True)
        out = numpy.zeros(len(uni), [('country', (numpy.bytes_, 3)),
                                     ('num_sites', int)])
        out['country'] = uni
        out['num_sites'] = cnt
        out.sort(order='num_sites')
        return out

    def lower_res(self, res=2):
        """
        Collapse together points within the same hexagon (with an
        edge of 84 km for res=2, the default).

        :returns: (reduce sitecol, list of arrays orig_sids)
        """
        sids_by_hex = general.AccumDict(accum=[])
        for sid, lon, lat in zip(self.sids, self.lons, self.lats):
            h = latlng_to_cell(lat, lon, res)
            sids_by_hex[h].append(sid)
        # build an array of shape (N, 2)
        latlons = F32([cell_to_latlng(h) for h in sids_by_hex])
        orig_sids = [U32(sids) for sids in sids_by_hex.values()]
        return self.from_points(latlons[:, 1], latlons[:, 0]), orig_sids

    def geohash(self, length):
        """
        :param length: length of the geohash in the range 1..8
        :returns: an array of N geohashes, one per site
        """
        ln = numpy.uint8(length)
        arr = CODE32[geohash(self['lon'], self['lat'], ln)]
        return [row.tobytes() for row in arr]

    def num_geohashes(self, length):
        """
        :param length: length of the geohash in the range 1..8
        :returns: number of distinct geohashes in the site collection
        """
        return len(numpy.unique(self.geohash(length)))

    def calculate_z1pt0(self):
        """
        Compute the column z1pt0 from the vs30 using a region-dependent
        formula for NGA-West2
        """
        self.array['z1pt0'] = calculate_z1pt0(self.vs30, self.countries)

    def calculate_z2pt5(self):
        """
        Compute the column z2pt5 from the vs30 using a region-dependent
        formula for NGA-West2
        """
        self.array['z2pt5'] = calculate_z2pt5(self.vs30, self.countries)

    def check_nan(self, fields):
        """
        Raise a ValueError if any of the given fields contains NaNs.
        ``fields`` may be a single field name or a sequence of them.
        """
        if isinstance(fields, str):
            fields = (fields,)
        for field in fields:
            try:
                values = getattr(self, field)
            except ValueError:  # in scenario test_case_14
                continue
            if not numpy.isnan(values).any():
                continue
            hint = (f" or set reference {param[field]} in the job file"
                    if field in param else "")
            raise ValueError(
                f"Missing {field} for one or more sites. Supply it "
                f"in the site model{hint}.")

    def __getstate__(self):
        return dict(array=self.array, complete=self.complete)

    def __getitem__(self, sid):
        """
        Return a site record
        """
        return self.array[sid]

    def __getattr__(self, name):
        if name in ('lons', 'lats'):  # legacy names
            return self.array[name[:-1]]
        if name == 'depths':
            try:
                return self.array['depth']
            except ValueError:  # missing depth
                return numpy.zeros_like(self.array['lon'])
        if name not in site_param_dt:
            raise AttributeError(name)
        return self.array[name]

    def __len__(self):
        """
        Return the number of sites in the collection.
        """
        return len(self.array)

    def __repr__(self):
        total_sites = len(self.complete.array)
        return '<SiteCollection with %d/%d sites>' % (
            len(self), total_sites)


def check_all_equal(mosaic_model, dicts, *keys):
    """
    Check all the dictionaries have the same value for the same key
    """
    if not dicts:
        return
    dic0 = dicts[0]
    for key in keys:
        for dic in dicts[1:]:
            if dic[key] != dic0[key]:
                raise RuntimeError(
                    'Inconsistent key %s!=%s while processing %s',
                    dic[key], dic0[key], mosaic_model)


def merge_without_dupl(array1, array2, uniquefield):
    """
    >>> dt = [('code', 'S1'), ('value', numpy.int32)]
    >>> a1 = numpy.array([('a', 1), ('b', 2)], dt)
    >>> a2 = numpy.array([('b', 2), ('c', 3)], dt)
    >>> merged, dupl = merge_without_dupl(a1, a2, 'code')
    >>> merged
    array([(b'a', 1), (b'b', 2), (b'c', 3)],
          dtype=[('code', 'S1'), ('value', '<i4')])
    >>> a2[dupl]
    array([(b'b', 2)], dtype=[('code', 'S1'), ('value', '<i4')])
    """
    dtype = {}
    for array in (array1, array2):
        for name in array.dtype.names:
            dtype[name] = array.dtype[name]
    dupl = numpy.isin(array2[uniquefield], array1[uniquefield])
    new = array2[~dupl]
    N = len(array1) + len(new)
    array = numpy.zeros(N, [(n, dtype[n]) for n in dtype])
    for n in dtype:
        if n in array1.dtype.names:
            array[n][:len(array1)] = array1[n]
        if n in array2.dtype.names:
            array[n][len(array1):] = new[n]
    return array, dupl


def read_sids(h5):
    """
    Read the IDs of the active sites without reading the site parameters.
    """
    grp = h5.getitem('sitecol')
    return grp['active' if 'active' in grp else 'sids'][()]


def read_sitecol(h5):
    """
    Read the site collection from one HDF5 file, including the files
    written by older versions of the engine, where a filtered collection
    was stored in `sitecol` and the complete one in `complete`.
    """
    sitecol = h5['sitecol']
    if sitecol is sitecol.complete and 'complete' in h5:
        sitecol.complete = h5['complete']
    return sitecol


def store_sitecol(h5, sitecol):
    """
    Replace the site collection in one file.
    """
    sitecol.check()
    try:
        h5['sitecol_tmp'] = sitecol
    except Exception:
        if 'sitecol_tmp' in h5:
            del h5['sitecol_tmp']
        raise
    if 'sitecol' in h5:
        del h5['sitecol']
    h5.move('sitecol_tmp', 'sitecol')
    if 'complete' in h5:
        del h5['complete']


def merge_sitecols(hdf5fnames, mosaic_model='', check_gmfs=False):
    """
    Merge site collections by custom site ID. Return the merged collection
    and one mapping from local to merged site IDs per file.

    If `check_gmfs` is set, assume there are `gmf_data` groups and
    make sure the attributes are consistent (i.e. the same over all files).
    """
    sitecols = []
    attrs = []
    for fname in hdf5fnames:
        with hdf5.File(fname, 'r') as f:
            sitecol = read_sitecol(f)
            sitecols.append(sitecol.complete if check_gmfs else sitecol)
            if check_gmfs:
                attrs.append(dict(f['gmf_data'].attrs))
    # a single file is renumbered too, since files written by older
    # versions of the engine can have gaps in the site IDs
    sitecol = sitecols[0]
    if len(sitecols) == 1 and numpy.array_equal(
            sitecol.complete.sids, numpy.arange(len(sitecol.complete))):
        return sitecol, []
    converters = [{sid: i for i, sid in enumerate(sitecol.sids)}]
    array = sitecol.array
    if len(sitecols) > 1:
        if attrs:
            check_all_equal(mosaic_model, attrs, '__pdcolumns__',
                            'effective_time', 'investigation_time')
        merged_ids = {}
        for sid, custom_id in enumerate(sitecol.custom_site_id):
            merged_ids.setdefault(custom_id, sid)
        for sc in sitecols[1:]:
            offset = len(array)
            array, dupl = merge_without_dupl(
                array, sc.array, 'custom_site_id')
            conv = {sid: merged_ids[custom_id] for sid, custom_id in
                    zip(sc.sids[dupl], sc.custom_site_id[dupl])}
            for sid, (local_id, custom_id) in enumerate(
                    zip(sc.sids[~dupl], sc.custom_site_id[~dupl]), offset):
                conv[local_id] = sid
                merged_ids.setdefault(custom_id, sid)
            converters.append(conv)
    new = sitecol.from_(array)
    new.make_complete()
    return new, converters
