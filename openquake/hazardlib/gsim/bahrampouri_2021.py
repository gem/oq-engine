# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2021-2026 GEM Foundation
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
Module exports :class:`BahrampouriEtAl2021Asc`,
:class:`BahrampouriEtAl2021SInter`,
:class:`BahrampouriEtAl2021SSlab`.
"""
import numpy as np
import shapely
from shapely.geometry import LineString

from openquake.hazardlib.gsim.base import GMPE, CoeffsTable
from openquake.hazardlib import const
from openquake.hazardlib.imt import IA
from openquake.hazardlib.geo.utils import OrthographicProjection


# coordinates from the author
# Honshu/Hokkaido volcanic front, traversed north-to-south so that walking
# along the polyline the right-hand side is west (backarc) and the left-hand
# side is east (forearc) per the paper's Figure 5 and 'Discussion' section.
HONSHU_LONLAT = np.array([
    (148.583, 45.417), (146.917, 44.450), (144.717, 43.683),
    (144.017, 43.600), (142.683, 43.500), (141.517, 43.400),
    (140.667, 42.050), (141.117, 41.267), (141.000, 40.450),
    (140.583, 39.033), (140.133, 37.733), (138.367, 36.600),
    (138.733, 35.383), (139.750, 33.133), (140.300, 30.483),
    (140.567, 28.317), (141.267, 25.417)])
# Kyushu volcanic front; enters only via the crossing dummy Ck.
KYUSHU_LONLAT = np.array([
    (127.067, 27.250), (128.983, 28.800), (130.217, 30.433),
    (130.817, 32.767), (131.600, 33.567), (131.850, 34.367)])

# Project the volcanic fronts to a local km frame once at module load so
# shapely planar operations produce km-consistent results. ctx.rrup is used
# as-is; the projection is only for classifying path sides and locating
# crossings of the hypocenter-to-site ray on the arcs.
_ALL_LONLAT = np.vstack([HONSHU_LONLAT, KYUSHU_LONLAT])
_PROJ = OrthographicProjection.from_(_ALL_LONLAT[:, 0], _ALL_LONLAT[:, 1])
_HONSHU_PTS = _PROJ(HONSHU_LONLAT[:, 0], HONSHU_LONLAT[:, 1]).T
HONSHU_KM = LineString(_HONSHU_PTS)
KYUSHU_KM = LineString(_PROJ(KYUSHU_LONLAT[:, 0], KYUSHU_LONLAT[:, 1]).T)


def _compute_magnitude(ctx, C, trt):
    """
    Compute the source term described in Eq. 7 for ASC and 9 for subduction
    """
    if trt == const.TRT.ACTIVE_SHALLOW_CRUST:
        fsource = (C['a1'] + C['a2'] * ctx.mag +
                   C['a3'] * np.maximum((ctx.mag - C['a4']), 0) +
                   C['a7'] * np.log((ctx.ztor) + 1))
    else:
        if trt == const.TRT.SUBDUCTION_INTERFACE:
            Finter = 1
        elif trt == const.TRT.SUBDUCTION_INTRASLAB:
            Finter = 0
        fsource = (C['a1'] + C['a2'] * ctx.mag +
                   C['a3'] * np.maximum((ctx.mag - C['a4']), 0) +
                   C['a5'] * np.maximum((ctx.mag - C['a6']), 0) +
                   C['a7'] * np.log((ctx.ztor) + 1) + C['a8'] * Finter)
    return fsource


def _get_source_saturation_term(ctx, C):
    """
    Compute the near source saturation as described in Eq. 11
    """
    h = (C['b9'] + C['b10'] * (ctx.mag - C['b7']) +
         C['b11'] * (ctx.mag - C['b7'])**2 +
         C['b12'] * (ctx.mag - C['b7'])**3)
    before = ctx.mag <= C['b7']
    after = ctx.mag > C['b8']
    h[before] = C['b5'] + C['b6'] * (ctx.mag[before] - C['b7'])
    h[after] = C['b13'] + C['b14'] * (ctx.mag[after] - C['b8'])
    return h


def _get_site_term(ctx, C):
    """
    Compute the linear site term Fsite = c1 * ln(Vs30) per Eq. 12.
    """
    fsite = C['c1'] * np.log(ctx.vs30)
    return fsite


def _get_stddevs(C):
    """
    Return (sigma, tau, phi) with the within-event term built as
    phi = sqrt(phi_ss**2 + phi_s2s**2); sigma is read directly from Table 1
    and tau is the between-event term (Eq. 4).
    """
    sig = C['sig']
    tau = C['tau']
    phi = np.sqrt(C['phi_ss']**2 + C['phi_s2s']**2)
    return sig, tau, phi


def _side_of_polyline(line_pts, pts):
    """
    Return +1 if each point lies to the left of the directed polyline (walking
    from the first vertex to the last), -1 if to the right. Side is defined
    by the polyline segment nearest to the point.
    """
    ax, ay = line_pts[:-1, 0], line_pts[:-1, 1]
    bx, by = line_pts[1:, 0], line_pts[1:, 1]
    dx, dy = bx - ax, by - ay
    den = dx * dx + dy * dy
    px = pts[:, 0:1]
    py = pts[:, 1:2]
    apx = px - ax[None, :]
    apy = py - ay[None, :]
    t = np.clip((apx * dx + apy * dy) / den, 0.0, 1.0)
    ex = apx - t * dx
    ey = apy - t * dy
    nearest = np.argmin(ex * ex + ey * ey, axis=1)
    idx = np.arange(len(pts))
    cross = dx[nearest] * apy[idx, nearest] - dy[nearest] * apx[idx, nearest]
    return np.where(cross >= 0, 1, -1)


def _get_backarc_fractions(rays, arc):
    """
    Fractions of the ray lengths lying on the backarc side of ``arc`` (right
    of the directed polyline). Each sub-segment between intersections is
    classified using its midpoint, so tangential contacts do not spuriously
    change the propagation region. Linear intersection pieces (ray exactly
    overlapping the arc) are skipped rather than allocated. Assumes that the
    rays cross the arc at least once; callers filter by ``shapely.crosses``.
    """
    rays = np.asarray(rays)
    points, idx = shapely.get_parts(
        shapely.intersection(rays, arc), return_index=True)
    ok = shapely.get_type_id(points) == shapely.GeometryType.POINT
    points, crossed = points[ok], idx[ok]
    lengths = shapely.length(rays)
    # breaks of the rays: the start, the intersections and the end
    n = np.arange(len(rays))
    idx = np.concatenate([n, crossed, n])
    dists = np.concatenate([
        np.zeros(len(rays)),
        shapely.line_locate_point(rays[crossed], points),
        lengths])
    order = np.lexsort([dists, idx])
    idx, dists = idx[order], dists[order]
    # sub-segments between consecutive breaks of the same ray
    same = idx[1:] == idx[:-1]
    idx, start, stop = idx[1:][same], dists[:-1][same], dists[1:][same]
    mids = shapely.line_interpolate_point(rays[idx], 0.5 * (start + stop))
    side = _side_of_polyline(
        shapely.get_coordinates(arc), shapely.get_coordinates(mids))
    back = np.where(side < 0, stop - start, 0.)
    return np.bincount(idx, back, len(rays)) / lengths


def _compute_volcanic_distances(ctx):
    """
    Return (Rrup_f, Rrup_b, Cm, Ck) per Bahrampouri et al. 2021.

    Rrup_b (backarc) and Rrup_f (forearc) are the portions of Rrup lying in
    each region, classified by the Honshu/Hokkaido volcanic front; they sum
    to ctx.rrup. The split is computed on the horizontal hypocenter-to-site
    ray and applied as a fraction of Rrup so that the per-km anelastic
    coefficients b3b / b3f act on the full rupture-distance path length.
    Non-crossing rays are classified by their midpoint, which is invariant
    under reversing hypocenter and site and avoids the ambiguity of placing
    either endpoint exactly on the arc. Cm and Ck are 1 if the horizontal
    path crosses the Honshu/Hokkaido or Kyushu volcanic front respectively,
    0 otherwise.
    """
    hx, hy = _PROJ(ctx.hypo_lon, ctx.hypo_lat)
    sx, sy = _PROJ(ctx.lon, ctx.lat)
    ray_coords = np.stack((np.column_stack([hx, hy]),
                           np.column_stack([sx, sy])), axis=1)
    rays = shapely.linestrings(ray_coords)
    cm = shapely.crosses(HONSHU_KM, rays).astype(int)
    ck = shapely.crosses(KYUSHU_KM, rays).astype(int)
    mid_side = _side_of_polyline(
        _HONSHU_PTS, np.column_stack([0.5 * (hx + sx), 0.5 * (hy + sy)]))
    on_back = (mid_side < 0).astype(float)
    rrup_b = on_back * ctx.rrup
    rrup_f = (1.0 - on_back) * ctx.rrup
    ok = cm == 1
    if ok.any():
        f_back = _get_backarc_fractions(rays[ok], HONSHU_KM)
        rrup_b[ok] = f_back * ctx.rrup[ok]
        rrup_f[ok] = (1.0 - f_back) * ctx.rrup[ok]
    return rrup_f, rrup_b, cm, ck


def _compute_distance(ctx, C, trt):
    """
    Compute Fpath per Eq. 8 for ASC or Eq. 10 for subduction, combining the
    magnitude-dependent saturation term, the forearc/backarc path portions
    (Rrup_f, Rrup_b) and the volcanic-front crossing dummies (Cm, Ck).
    The ``f`` and ``b`` suffixes on the local variables and the b3f / b3b
    coefficients stand for forearc and backarc respectively.
    """
    rrup_f, rrup_b, cm, ck = _compute_volcanic_distances(ctx)
    sst = _get_source_saturation_term(ctx, C)
    tmp = (10**sst)**2
    if trt == const.TRT.ACTIVE_SHALLOW_CRUST:
        fpath = (C['b1']*(np.log(np.sqrt((ctx.rrup**2) + tmp))) +
                 C['b3b'] * rrup_b + C['b3f'] * rrup_f +
                 C['b4m']*cm + C['b4k']*ck)
    else:
        if trt == const.TRT.SUBDUCTION_INTERFACE:
            Finter = 1
        elif trt == const.TRT.SUBDUCTION_INTRASLAB:
            Finter = 0
        fpath = ((C['b1'] +
                  C['b2']*Finter) * (np.log(np.sqrt((ctx.rrup**2) + tmp))) +
                 C['b3b'] * rrup_b + C['b3f'] * rrup_f +
                 C['b4m']*cm + C['b4k']*ck)
    return fpath


def _get_arias_intensity_term(ctx, C, trt):
    """
    Compute the linear part of ln(Ia) per Eq. 6:
    ln(Ia)_l = Fsource + Fpath + Fsite.
    """
    linear_term = (_compute_magnitude(ctx, C, trt) +
                   _compute_distance(ctx, C, trt) +
                   _get_site_term(ctx, C))
    return linear_term


def _get_arias_intensity_second_term(ctx, C, linear_term):
    """
    Compute the second term of Eq. 5: the Vs30-dependent nonlinear site term
    that is added to ln(Ia)_l to obtain the mean ln(Ia).
    """
    # the Vs30 is capped at 1100 m/s before computing the site factor
    t1 = np.exp(C['c3']*(np.minimum(ctx.vs30, 1100)-280))
    t2 = np.exp(C['c3']*(1100-280))
    tmp = (np.exp(linear_term) + C['c4']) / C['c4']
    t3 = np.log(tmp)
    ia_2 = C['c2'] * (t1 - t2) * t3
    return ia_2


class BahrampouriEtAl2021Asc(GMPE):
    """
    Implements GMPE by Mahdi Bahrampouri, Adrian Rodriguez-Marek and Russell A
    Green developed from the Kiban-Kyoshin network (KiK)-net database. This
    GMPE is specifically derived for arias intensity. This GMPE is described in
    a paper published in 2021 on Earthquake Spectra, Volume 37, Pg 428-448 and
    titled 'Ground motion prediction equations for Arias Intensity using the
    Kik-net database'.
    """

    #: Supported tectonic region type is active shallow crust
    DEFINED_FOR_TECTONIC_REGION_TYPE = const.TRT.ACTIVE_SHALLOW_CRUST

    #: Supported intensity measure type is Arias intensity
    DEFINED_FOR_INTENSITY_MEASURE_TYPES = {IA}

    #: Supported intensity measure component is geometric mean
    DEFINED_FOR_INTENSITY_MEASURE_COMPONENT = const.IMC.GEOMETRIC_MEAN

    #: Supported standard deviation types are inter-event, intra-event and
    #: total (Eq. 4 and Table 1).
    DEFINED_FOR_STANDARD_DEVIATION_TYPES = {
        const.StdDev.TOTAL, const.StdDev.INTER_EVENT, const.StdDev.INTRA_EVENT}

    #: Required site parameters are Vs30 and coordinates of the site
    REQUIRES_SITES_PARAMETERS = {'lon', 'lat', 'vs30'}

    #: Required rupture parameters are magnitude, Ztor and hypocentre
    #: location (used for the forearc/backarc path split).
    REQUIRES_RUPTURE_PARAMETERS = {'mag', 'ztor', 'hypo_lon', 'hypo_lat'}

    #: Required distance measure is Rrup (closest distance to rupture).
    REQUIRES_DISTANCES = {'rrup'}

    def compute(self, ctx: np.recarray, imts, mean, sig, tau, phi):
        """
        See :meth:`superclass method
        <.base.GroundShakingIntensityModel.compute>`
        for spec of input and result values.
        """
        trt = self.DEFINED_FOR_TECTONIC_REGION_TYPE

        for m, imt in enumerate(imts):
            C = self.COEFFS[imt]
            # Mean ln(Ia) is Eq. 5 applied on top of the linear term Eq. 6.
            linear_term = _get_arias_intensity_term(ctx, C, trt)
            mean[m] = (linear_term +
                       _get_arias_intensity_second_term(ctx, C, linear_term))
            sig[m], tau[m], phi[m] = _get_stddevs(C)

    #: Ia coefficients from Table 1 of the paper
    COEFFS = CoeffsTable(sa_damping=5, table="""    IMT      a1     a2      a3    a4    a7     b1      b3b    b3f     b4m     b4k      b5    b6   b7   b8     b9    b10    b11     b12     b13   b14     c1      c2      c3    c4   phi_ss    tau    phi_s2s   sig
    ia    -4.2777 2.9352 -2.3986 7.0 0.7008 -2.8299 -0.0039 -0.0016 -0.6542 -0.2876 0.7497 0.43 5.744 7.744 0.7497 0.43 -0.0488 -0.08312 1.4147 0.235 -1.1076 -0.3607 -0.0077 0.35 0.761585 0.77617 0.840053 1.374096
    """)


class BahrampouriEtAl2021SInter(GMPE):
    """
    Implements GMPE by Mahdi Bahrampouri, Adrian Rodriguez-Marek and Russell A
    Green developed from the Kiban-Kyoshin network (KiK)-net database. This
    GMPE is specifically derived for arias intensity. This GMPE is described in
    a paper published in 2021 on Earthquake Spectra, Volume 37, Pg 428-448 and
    titled 'Ground motion prediction equations for Arias Intensity using the
    Kik-net database'.
    """

    #: Supported tectonic region type is SUBDUCTION INTERFACE
    DEFINED_FOR_TECTONIC_REGION_TYPE = const.TRT.SUBDUCTION_INTERFACE

    #: Supported intensity measure type is Arias intensity
    DEFINED_FOR_INTENSITY_MEASURE_TYPES = {IA}

    #: Supported intensity measure component is geometric mean
    DEFINED_FOR_INTENSITY_MEASURE_COMPONENT = const.IMC.GEOMETRIC_MEAN

    #: Supported standard deviation types are inter-event, intra-event and
    #: total (Eq. 4 and Table 1).
    DEFINED_FOR_STANDARD_DEVIATION_TYPES = {
        const.StdDev.TOTAL, const.StdDev.INTER_EVENT, const.StdDev.INTRA_EVENT}

    #: Required site parameters are Vs30 and coordinates of the site
    REQUIRES_SITES_PARAMETERS = {'lon', 'lat', 'vs30'}

    #: Required rupture parameters are magnitude, Ztor and hypocentre
    #: location (used for the forearc/backarc path split).
    REQUIRES_RUPTURE_PARAMETERS = {'mag', 'ztor', 'hypo_lon', 'hypo_lat'}

    #: Required distance measure is Rrup (closest distance to rupture).
    REQUIRES_DISTANCES = {'rrup'}

    def compute(self, ctx: np.recarray, imts, mean, sig, tau, phi):
        """
        See :meth:`superclass method
        <.base.GroundShakingIntensityModel.compute>`
        for spec of input and result values.
        """
        trt = self.DEFINED_FOR_TECTONIC_REGION_TYPE
        for m, imt in enumerate(imts):
            C = self.COEFFS[imt]
            # Mean ln(Ia) is Eq. 5 applied on top of the linear term Eq. 6.
            linear_term = _get_arias_intensity_term(ctx, C, trt)
            mean[m] = (linear_term +
                       _get_arias_intensity_second_term(ctx, C, linear_term))
            sig[m], tau[m], phi[m] = _get_stddevs(C)

    #: Ia coefficients from Table 1 of the paper
    COEFFS = CoeffsTable(sa_damping=5, table="""    IMT      a1      a2      a3   a4      a5     a6    a7      a8      b1      b2      b3b      b3f      b4m      b4k      b5      b6    b7      b8    b9      b10      b11      b12    b13     b14      c1      c2      c3      c4      phi_ss   tau     phi_s2s    sig
    ia    -0.6169  2.5269  1.531  6.5  -3.2923  7.5  0.5462  0.6249  -2.7534  -0.2816  -0.0044  -0.003  -1.2608  -0.2992  0.7497  0.43  5.744  7.744  0.7497  0.43  -0.0488  -0.08312  1.4147  0.235  -1.3763  -0.1003  -0.0069  0.356  0.73761  0.92179  1.12747  1.632469
    """)


class BahrampouriEtAl2021SSlab(GMPE):
    """
    Implements GMPE by Mahdi Bahrampouri, Adrian Rodriguez-Marek and Russell A
    Green developed from the Kiban-Kyoshin network (KiK)-net database. This
    GMPE is specifically derived for arias intensity. This GMPE is described in
    a paper published in 2021 on Earthquake Spectra, Volume 37, Pg 428-448 and
    titled 'Ground motion prediction equations for Arias Intensity using the
    Kik-net database'.
    """

    #: Supported tectonic region type is SUBDUCTION INTRASLAB
    DEFINED_FOR_TECTONIC_REGION_TYPE = const.TRT.SUBDUCTION_INTRASLAB

    #: Supported intensity measure type is Arias intensity
    DEFINED_FOR_INTENSITY_MEASURE_TYPES = {IA}

    #: Supported intensity measure component is geometric mean
    DEFINED_FOR_INTENSITY_MEASURE_COMPONENT = const.IMC.GEOMETRIC_MEAN

    #: Supported standard deviation types are inter-event, intra-event and
    #: total (Eq. 4 and Table 1).
    DEFINED_FOR_STANDARD_DEVIATION_TYPES = {
        const.StdDev.TOTAL, const.StdDev.INTER_EVENT, const.StdDev.INTRA_EVENT}

    #: Required site parameters are Vs30 and coordinates of the site
    REQUIRES_SITES_PARAMETERS = {'lon', 'lat', 'vs30'}

    #: Required rupture parameters are magnitude, Ztor and hypocentre
    #: location (used for the forearc/backarc path split).
    REQUIRES_RUPTURE_PARAMETERS = {'mag', 'ztor', 'hypo_lon', 'hypo_lat'}

    #: Required distance measure is Rrup (closest distance to rupture).
    REQUIRES_DISTANCES = {'rrup'}

    def compute(self, ctx: np.recarray, imts, mean, sig, tau, phi):
        """
        See :meth:`superclass method
        <.base.GroundShakingIntensityModel.compute>`
        for spec of input and result values.
        """
        trt = self.DEFINED_FOR_TECTONIC_REGION_TYPE
        for m, imt in enumerate(imts):
            C = self.COEFFS[imt]
            # Mean ln(Ia) is Eq. 5 applied on top of the linear term Eq. 6.
            linear_term = _get_arias_intensity_term(ctx, C, trt)
            mean[m] = (linear_term +
                       _get_arias_intensity_second_term(ctx, C, linear_term))
            sig[m], tau[m], phi[m] = _get_stddevs(C)

    #: Ia coefficients from Table 1 of the paper
    COEFFS = CoeffsTable(sa_damping=5, table="""    IMT      a1      a2      a3   a4      a5     a6    a7      a8      b1      b2      b3b      b3f      b4m      b4k      b5      b6    b7      b8    b9      b10      b11      b12    b13     b14      c1      c2      c3      c4      phi_ss   tau     phi_s2s    sig
    ia    -0.6169  2.5269  1.531  6.5  -3.2923  7.5  0.5462  0.6249  -2.7534  -0.2816  -0.0044  -0.003  -1.2608  -0.2992  0.7497  0.43  5.744  7.744  0.7497  0.43  -0.0488  -0.08312  1.4147  0.235  -1.3763  -0.1003  -0.0069  0.356  0.73761  0.92179  1.12747  1.632469
    """)
