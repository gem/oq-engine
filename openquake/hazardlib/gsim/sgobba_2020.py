# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2020, GEM Foundation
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
Module exports :class:`SgobbaEtAl2020`
"""

import os
import numpy as np
import pandas as pd
from scipy.constants import g as gravity_acc
from scipy.spatial import cKDTree

from openquake.hazardlib.geo import Point, Polygon
from openquake.hazardlib import const
from openquake.hazardlib.geo.mesh import Mesh
from openquake.hazardlib.imt import PGA, SA
from openquake.hazardlib.gsim.base import GMPE, CoeffsTable


LOG10 = np.log(10.0)


# From http://www.csgnetwork.com/degreelenllavcalc.html
LEN_1_DEG_LAT_AT_43pt5 = 111.10245
LEN_1_DEG_LON_AT_43pt5 = 80.87665

DATA_FOLDER = os.path.join(os.path.dirname(__file__), 'sgobba_2020')

REGIONS = {
    '1': [[13.37, 42.13], [13.60, 42.24], [13.48, 42.51], [13.19, 42.36]],
    '4': [[13.26, 42.41], [13.43, 42.49], [13.27, 43.02], [12.96, 42.86]],
    '5': [[13.03, 42.90], [13.21, 42.99], [13.10, 43.13], [12.90, 43.06]]}

CONSTS = {'Mh': 5.0,
          'Rref': 1.0,
          'PseudoDepth': 6.0}


def _interp_rows(x, xp, fp):
    """
    Return np.interp(x, xp, fp[i]) for all the rows fp[i] at once, with
    the same arithmetic of np.interp. Used for the coefficients of the
    sites, to avoid a Python loop over the sites.
    """
    if x <= xp[0]:
        return fp[:, 0]
    if x >= xp[-1]:
        return fp[:, -1]
    j = np.searchsorted(xp, x, side='right') - 1
    if xp[j] == x:
        return fp[:, j]
    slope = (fp[:, j + 1] - fp[:, j]) / (xp[j + 1] - xp[j])
    return slope * (x - xp[j]) + fp[:, j]


def _get_clusters(cluster, regions, ctx):
    """
    Get the cluster of each site. The use can specify various options
    through the cluster parameter. The available options are:

    - cluster = ''
        In this case the code finds the most appropriate correction using
        the rupture position
    - cluster = 0
        No cluster correction
    - cluser = 1 or 4 or 5
        The code uses the correction for the given cluster
    """
    shape = ctx.sids.shape
    clusters = np.zeros(shape, dtype=int)
    # no cluster correction if cluster == 0
    if cluster == 0:
        return clusters
    if cluster == '':
        # there are few unique hypocenters
        hypos, inv = np.unique(
            ctx.hypo_lon + 1j * ctx.hypo_lat, return_inverse=True)
        mesh = Mesh(hypos.real, hypos.imag)
        found = np.zeros(len(hypos), dtype=int)
        for key, poly in regions.items():
            found[poly.intersects(mesh) & (found == 0)] = key
        clusters = found[inv]
    else:
        clusters[:] = cluster
    return clusters


def _cluster_correction(dat, coeffs, C, clusters, imt):
    """
    Get the cluster correction of the sites, given their clusters
    (0 for the sites without cluster)
    """
    shape = clusters.shape
    correction = np.zeros(shape)
    # st.dev.
    tau_L2L = np.full(shape, C['tau_L2L'])
    Bp_model = np.zeros(shape)
    phi_P2P = np.full(shape, C['phi_P2P'])
    # if IN clusters apply corrections; OUT clusters retain defaults
    for cluster in np.unique(clusters[clusters != 0]):
        selected = clusters == cluster
        # Cluster coefficients
        data, data2 = coeffs[int(cluster)]
        # Compute the coefficients, once for each index of the sites
        per = imt.period
        uniq, inv = np.unique(dat.idxs[selected], return_inverse=True)
        corr = _interp_rows(per, dat.PERIODS, data[uniq, 0:5])
        # compute st.dev.
        bp = _interp_rows(per, dat.PERIODS, data2[uniq, 0:5])
        correction[selected] = corr[inv]
        Bp_model[selected] = bp[inv]
        # Adding L2L correction
        label = "dL2L_cluster{:d}".format(cluster)
        correction[selected] += C[label]
        tau_L2L[selected] = 0
        phi_P2P[selected] = 0
    return correction, tau_L2L, Bp_model, phi_P2P


def _get_distance_term(C, mag, ctx):
    """
    Eq.3 - page 3
    """
    term1 = C['c1'] * (mag - C['mref']) + C['c2']
    tmp = np.sqrt(ctx.rjb**2 + CONSTS['PseudoDepth']**2)
    term2 = np.log10(tmp / CONSTS['Rref'])
    term3 = C['c3'] * (tmp - CONSTS['Rref'])
    return term1 * term2 + term3


def _get_magnitude_term(C, mag):
    """
    Eq.2 - page 3
    """
    return np.where(mag <= CONSTS['Mh'],
                    C['b1'] * (mag - CONSTS['Mh']),
                    C['b2'] * (mag - CONSTS['Mh']))


def _get_site_correction(dat, smodel, betaS2S, shape, imt):
    """
    Get site correction
    """
    # Compute the coefficients, once for each index of the sites
    phi_S2Sref = np.zeros(shape)
    per = imt.period
    uniq, inv = np.unique(dat.idxs, return_inverse=True)
    corr = _interp_rows(per, dat.PERIODS, smodel[uniq, 0:5])
    # stand.dev.
    bs = _interp_rows(per, dat.PERIODS, betaS2S[uniq, 0:5])
    return corr[inv], bs[inv], phi_S2Sref


class Data(object):
    """Helper class: the indexes of the sites and the periods"""
    def __init__(self, idxs, periods):
        self.idxs = idxs
        self.PERIODS = periods


# NB: the coefficients and the region polygons are read or built in
# __init__; compute does one KDTree query and the cluster tests per call
class SgobbaEtAl2020(GMPE):
    """
    Implements the GMM proposed by Sgobba et al. (2020).
    Warning:
    This GMM is not meant for national models where it would be too slow,
    it is meant for scenario calculations.

    :param event_id:
        An event ID from `event.csv`. Use an empty string for no event.
    :param directionality:
        A boolean
    :param cluster:
        If empty, the OQ Engine finds the corresponding cluster
        using the rupture epicentral location.
        If cluster=0, no cluster correction applied.
        Otherwise, if an integer ID is provided, that
        corresponds to the cluster id (available cluster indexes are 1, 4
        and 5), the corresponding correction id applied.
    """
    #: Supported tectonic region type is 'active shallow crust'
    DEFINED_FOR_TECTONIC_REGION_TYPE = const.TRT.ACTIVE_SHALLOW_CRUST

    #: Set of :mod:`intensity measure types <openquake.hazardlib.imt>`
    #: this GSIM can calculate. A set should contain classes from module
    #: :mod:`openquake.hazardlib.imt`.
    DEFINED_FOR_INTENSITY_MEASURE_TYPES = {PGA, SA}

    #: Supported intensity measure component is the geometric mean of two
    #: horizontal components
    DEFINED_FOR_INTENSITY_MEASURE_COMPONENT = const.IMC.GEOMETRIC_MEAN

    #: Supported standard deviation types are inter-event, intra-event
    #: and total
    DEFINED_FOR_STANDARD_DEVIATION_TYPES = {
        const.StdDev.TOTAL, const.StdDev.INTER_EVENT, const.StdDev.INTRA_EVENT}

    #: Required site parameters are lon and lat
    REQUIRES_SITES_PARAMETERS = {'lon', 'lat'}

    #: Required rupture parameters is magnitude, hypo_lat, hypo_lon
    REQUIRES_RUPTURE_PARAMETERS = {'mag', 'hypo_lon', 'hypo_lat'}

    #: Required distance measure is Rjb
    REQUIRES_DISTANCES = {'rjb'}

    PERIODS = np.array([0, 0.2, 0.50251256281407, 1.0, 2.0])

    def __init__(self, event_id='', directionality=False, cluster='',
                 site=False, bedrock=False):
        self.event_id = event_id or ''
        self.directionality = directionality
        self.cluster = cluster
        self.site = site
        self.bedrock = bedrock
        # Get site indexes. They are used for the site correction and the
        # cluster (path) correction
        # Load the coordinate of the grid
        fname = os.path.join(DATA_FOLDER, 'grid.csv')
        coo = np.fliplr(np.loadtxt(fname, delimiter=";"))
        self.kdt = cKDTree(coo)

        # Load the table with the between event coefficients
        if self.event_id:
            fname = os.path.join(DATA_FOLDER, 'event.csv')
            # Create dataframe with events
            df = pd.read_csv(fname, dtype={'id': str})
            df.set_index('id', inplace=True)
            self.df = df
            assert event_id in df.index.values
        # Site coefficients, only if the site correction is applied
        self.Smodel = self.betaS2S = None
        if site and bedrock is False:
            fname = os.path.join(DATA_FOLDER, "S_model.csv")
            self.Smodel = np.loadtxt(fname, delimiter=",", skiprows=1)
            fname = os.path.join(DATA_FOLDER, "beta_dS2S.csv")
            self.betaS2S = np.loadtxt(fname, delimiter=",", skiprows=1)
        # Cluster coefficients, only for the clusters that can be used
        if cluster == '':
            ids = [int(key) for key in REGIONS]
        else:
            ids = [int(cluster)] if int(cluster) else []
        self.cluster_coeffs = {}
        for cl in ids:
            fname = os.path.join(DATA_FOLDER,
                                 'P_model_cluster{:d}.csv'.format(cl))
            data = np.loadtxt(fname, delimiter=",", skiprows=1)
            # for st.dev.
            fname2 = os.path.join(
                DATA_FOLDER, 'beta_dP2P_cluster{:d}.csv'.format(cl))
            data2 = np.loadtxt(fname2, delimiter=",", skiprows=1)
            self.cluster_coeffs[cl] = data, data2
        # Region polygons of the clusters, built once
        self.regions = {}
        for key in REGIONS:
            coo = np.array(REGIONS[key])
            pnts = [Point(lo, la) for lo, la in zip(coo[:, 0], coo[:, 1])]
            self.regions[int(key)] = Polygon(pnts)

    def compute(self, ctx: np.recarray, imts, mean, sig, tau, phi):
        """
        Eq.1 - page 2
        """
        # the cluster of each site does not depend on the IMT
        clusters = _get_clusters(self.cluster, self.regions, ctx)
        # the lookup in the kdtree is done once for all the IMTs and only
        # if there is a site correction or a cluster correction
        idxs = None
        if self.Smodel is not None or clusters.any():
            points = np.array([ctx.lon, ctx.lat]).T  # shape (N, 2)
            _dsts, idxs = self.kdt.query(points)
        dat = Data(idxs, self.PERIODS)
        for m, imt in enumerate(imts):
            # Ergodic coeffs
            C = self.COEFFS[imt]
            # between-event
            if self.event_id:
                label = "dBe_{:s}".format(str(imt))
                self.be = self.df.loc[self.event_id][label]
                self.be_std = 0.0
            else:
                self.be_std = C['tau_ev']
                self.be = 0.0
            # Site correction
            sc = 0
            phi_S2Sref = C['phi_S2S_ref']
            Bs_model = np.zeros(ctx.sids.shape)
            if self.site and self.bedrock is False:
                sc, Bs_model, phi_S2Sref = _get_site_correction(
                    dat, self.Smodel, self.betaS2S, ctx.sids.shape, imt)

            cc, tau_L2L, Bp_model, phi_P2P = _cluster_correction(
                dat, self.cluster_coeffs, C, clusters, imt)
            # Get mean
            mean[m] = (C['a'] + _get_magnitude_term(C, ctx.mag) +
                       _get_distance_term(C, ctx.mag, ctx) +
                       sc + cc + self.be)
            # To natural logarithm and fraction of g
            mean[m] = mean[m] * LOG10 - np.log(gravity_acc * 100)
            # Get stds
            std = np.sqrt(C['sigma_0'] ** 2 + self.be_std ** 2 + tau_L2L ** 2 +
                          Bs_model + phi_S2Sref ** 2 + Bp_model + phi_P2P ** 2)
            sig[m] = std * LOG10
            tau[m] = self.be_std * LOG10
            phi[m] = np.sqrt(std ** 2 - self.be_std ** 2) * LOG10

    COEFFS = CoeffsTable(sa_damping=5., table="""\
    IMT                a                   b1                  b2                   c1                   c2                    c3                     mref               tau_ev              tau_L2L               phi_S2S_ref   phi_S2S              phi_P2P             sigma_0            dL2L_cluster1          dL2L_cluster4         dL2L_cluster5
    pga               2.92178299969904    0.549352522898805   0.195787600661646    0.182324348626393    -1.56833817017883     -0.00277072348000775   3.81278167434967   0.148487352282019   0.0244729216674648    0.2011        0.249446934633114    0.129067143622624   0.194457660872416  -0.0144001959308384    -0.0141006684390188   -0.0814912207894038
    0.2               3.23371734550753    0.718110435825521   0.330819511910566    0.101391376086178    -1.47499081134392     -0.00235944669544279   3.52085298608413   0.142257128473462   0.0142903160948886    0.2049        0.25356556670542     0.108002263739343   0.211634711188527  -0.0295313493684611    -0.0242995747709838   -0.0779761977475732
    0.50251256281407  3.16050217205595    0.838494386998919   0.466787811642044    0.105723089676       -1.48056328666322      0                     4.87194107479204   0.118125529818761   0.0131546256192079    0.1419        0.230442366433058    0.0959080118602377  0.191012833298469   0.00929098048437728   -0.00995372305434456  -0.00828100722167989
    1                 2.58227846237728    0.85911311807545    0.519131261495525    0.146088352194266    -1.28019118368202      0                     5.42555199253122   0.124229747688977   2.39299038437967e-08  0.1153        0.212408309867869    0.118568732468557   0.176037658051544   0.000737173026444824  -0.00123578210338215   0.000181351036566464
    2                 1.88792168738756    0.727248116061721   0.47362977053987     0.244695132922949    -1.19816952711971      0                     5.26896508895249   0.127711124129548   8.69064652723658e-09  0.1078        0.189154038588083    0.119572905421336   0.183045950697286   5.60984632803441e-15  -1.18288330352055e-14  9.31778101896791e-15
    """)
