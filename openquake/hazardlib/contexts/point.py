# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2018-2026 GEM Foundation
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

"""Build contexts for point sources and their planar ruptures."""

import numpy

from openquake.baselib.general import RecordBuilder
from openquake.hazardlib.geo.mesh import Mesh
from openquake.hazardlib.geo.surface.planar import (
    project, project_back, get_distances_planar)
from openquake.hazardlib.tom import NegativeBinomialTOM

PSD_EXACT = 1000  # km, pointsource_distance considered exact (see autogrid)

# REQUIRES_DISTANCES names that mean "give me closest-point coordinates";
# all four populate ctx.clon / ctx.clat / ctx.cdep as a triple from the
# single surface.get_closest_points() call.
CLOSEST_KEYS = frozenset({'clon', 'clat', 'cdep', 'clon_clat'})

# Limit in km to the rupture radius used to determine the close sites, see
# _get_switching_radii
MAX_RADIUS = 50.

# Fields skipped by minimum_distance clipping. The floor is only
# meaningful for scalar distance magnitudes (rrup, rjb, rhypo, repi);
# clipping angular lon/lat or the signed rx / ry0 would silently
# corrupt the GMM's hanging-wall / on-strike branches.
UNCLIPPED_DISTANCE_COLS = frozenset({'clon', 'clat', 'cdep', 'rx', 'ry0'})


# estimate of the contexts that the point sources underlying a gridded
# source would generate without gridding and without the pointsource
# distance approximation: for each magnitude, nphc contexts for each site
# within the magnitude distance, being nphc the number of nodal planes
# times the number of hypocenters; the distances are approximated with the
# distances `cdist` from the location of the gridded source
def _count_nogrid(src, cdist, magdist):
    cdist = numpy.sort(cdist)
    nctxs = 0
    for psrc in getattr(src, 'pointsources', [src]):
        mdists = [magdist[mag] for mag, _rate in
                  psrc.get_annual_occurrence_rates() if mag in magdist]
        nctxs += psrc.count_num_nphc() * numpy.searchsorted(
            cdist, mdists, 'right').sum()
    return nctxs


# generator of tuples (ks, rup_index, mag, magdist, planars, sites), being
# ks the indices of the pointsource distances (sorted) for which the
# planars must be used; called first in preclassical with a reduced sitecol
# and then in classical with a single distance; in the calibration of the
# pointsource_distance (see autogrid) the contexts for several distances
# are built at once, sharing the planars and the contexts
def _sextets(cmaker, src, sitecol, psdists):
    magdist = {mag: cmaker.maximum_distance(mag)
               for mag, _rate in src.get_annual_occurrence_rates()}
    # cmaker.maximum_distance(mag) can be 0 if outside the mag range, and
    # it is 0 for all the magnitudes if the source has no magnitude inside
    # the range, which can happen since for the sources modified by the
    # uncertainties the magnitude filtering is performed in the classical
    # workers and not in the preclassical (see filter_mag)
    valid = {mag: dist for mag, dist in magdist.items() if dist > 0}
    if not valid:  # the source is irrelevant, no site is in range
        return
    maxmag = max(valid)
    maxdist = valid[maxmag]
    cdist = sitecol.get_cdist(src.location)
    # Reuse the rupture radii while handling this source; get_psdist is
    # called once per rupture and recomputing the whole vector is expensive.
    radii = src._get_rupture_projection_radii()
    mask = cdist <= maxdist + src.max_radius(maxdist, radii)
    sites = sitecol.filter(mask)
    if sites is None:
        return
    if getattr(src, 'count_nogrid', False):  # see classical.store_grid
        cmaker.cfactor[4] += _count_nogrid(src, cdist[mask], valid)

    ks = tuple(range(len(psdists)))
    # splitting by magnitude
    if src.count_num_nphc() == 1:
        yield from _sextets_single(cmaker, src, magdist, ks, sites)
    else:
        yield from _sextets_multi(cmaker, src, magdist, ks, sites,
                                  cdist[mask], psdists, radii)


# sextets for the sources with one rupture per magnitude, i.e. a single
# nodal plane and hypocenter, the same for all the distances; if
# batch_point_sources is set, all the magnitudes are yielded at once
def _sextets_single(cmaker, src, magdist, ks, sites):
    minmag = cmaker.maximum_distance.x[0]
    maxmag = cmaker.maximum_distance.x[-1]
    with cmaker.ir_mon:
        # building planar geometries
        planardict = src.get_planar(cmaker.shift_hypo)
    kept = getattr(src, 'mag_rates', planardict)  # see round_sources
    if (getattr(cmaker, 'batch_point_sources', False) and
            not cmaker.fewsites):
        items = [(mag, pla[0]) for mag, pla in planardict.items()
                 if minmag <= mag <= maxmag and mag in kept]
        if items:
            mags = numpy.array([mag for mag, _pla in items])
            mdists = numpy.array([magdist[mag] for mag in mags])
            planars = numpy.concatenate(
                [pla for _mag, pla in items]).view(numpy.recarray)
            yield ks, 0, mags, mdists, [planars], sites
        return
    for m, (mag, pla) in enumerate(planardict.items()):
        if minmag <= mag <= maxmag and mag in kept:
            yield ks, m, mag, magdist[mag], pla, sites


# The sites are close to a source or far from it depending on the radius of the
# largest rupture, for all the magnitudes. By using the radius of each
# magnitude, the sites a bit over the distance of the small magnitudes would
# use the mean ruptures even if they are near the source, underestimating the
# hazard; moreover, the magnitude rounding would be wrong at the boundary.
# MAX_RADIUS is needed for the sources with a rare magnitude 9, otherwise all
# the sites would be close; the ruptures over the limit use their own radius
def _get_switching_radii(radii, magdist):
    maxradius = max([radius for radius, mdist in zip(radii, magdist.values())
                     if mdist > 0], default=0)
    return numpy.maximum(radii, min(maxradius, MAX_RADIUS))


# sextets for the sources with several nodal planes/hypocenters (including
# the collapsed point sources): for each magnitude the sites far from the
# source use the mean rupture, while the close sites use all the ruptures;
# cd are the distances of the sites from the location of the source
def _sextets_multi(cmaker, src, magdist, ks, sites, cd, psdists, radii):
    minmag = cmaker.maximum_distance.x[0]
    maxmag = cmaker.maximum_distance.x[-1]
    # NB: the planar geometries are built only for the sources with close
    # sites; for the collapsed point sources they are built for all the
    # underlying point sources, so they are expensive and they are needed
    # only if some site is within the pointsource distance (in alaska
    # building them upfront was taking 1/3 of the total runtime)
    planardict = None
    means = src.get_planar(iruptures=True)
    kept = getattr(src, 'mag_rates', means)  # see round_sources
    radii = _get_switching_radii(radii, magdist)
    for m, (mag, meanpla) in enumerate(means.items()):
        if mag > maxmag or mag < minmag or mag not in kept:
            continue
        mdist = magdist[mag]
        # far sites use the mean rupture,
        # close sites use all the nodal planes/hypocenters
        # NB: having a good psdist is essential for performance!
        psdist = numpy.array([src.get_psdist(m, mag, psd, magdist, radii)
                              for psd in psdists])
        # a site of band i, i.e. psdist[i-1] < cd <= psdist[i], is far
        # for the distances before i and close for the others
        bands = numpy.searchsorted(psdist, cd)
        if (bands < len(ks)).any():  # some site is close
            if planardict is None:
                with cmaker.ir_mon:
                    # building planar geometries
                    planardict = src.get_planar(cmaker.shift_hypo)
            allpla = planardict[mag]
        if cmaker.fewsites:
            # all the sites are far for the distances without close sites
            nfar = bands.min()
            if nfar:  # common for small mag
                yield ks[:nfar], m, mag, mdist, meanpla, sites
            if nfar < len(ks):  # something is close
                yield ks[nfar:], m, mag, mdist, allpla, sites
            continue
        for i in range(1, len(ks) + 1):
            far = sites.filter(bands == i)
            if far is not None:
                yield ks[:i], m, mag, mdist, meanpla, far
        for i in range(len(ks)):
            close = sites.filter(bands == i)
            if close is not None:
                yield ks[i:], m, mag, mdist, allpla, close


# helper used to populate contexts for planar ruptures
def _get_ctx_planar(cmaker, builder, mag, mrate, magi, planar, sites,
                    src, tom, siteparams, ruptparams):
    zeroctx = builder.zeros((len(planar), len(sites)))  # shape (N, U)
    if cmaker.fewsites:
        offset = src.offset + magi * len(planar)
        rup_ids = zeroctx['rup_id'].T  # numpy trick, shape (U, N)
        rup_ids[:] = numpy.arange(offset, offset+len(planar))

    # computing distances
    rrup, xx, yy = project(planar, sites.xyz)  # (3, U, N)
    # get the closest points on the surface
    closest_keys = cmaker.REQUIRES_DISTANCES & CLOSEST_KEYS
    if cmaker.fewsites or closest_keys:
        closest = project_back(planar, xx, yy)  # (3, U, N)
    # set distances
    zeroctx['rrup'] = rrup
    for par in cmaker.REQUIRES_DISTANCES - {'rrup'} - closest_keys:
        zeroctx[par] = get_distances_planar(planar, sites, par)
    # Skip coordinate-like fields so minimum_distance only floors scalar
    # distance magnitudes (see UNCLIPPED_DISTANCE_COLS).
    for par in cmaker.REQUIRES_DISTANCES - closest_keys - UNCLIPPED_DISTANCE_COLS:
        dst = zeroctx[par]
        if cmaker.minimum_distance:
            dst[dst < cmaker.minimum_distance] = cmaker.minimum_distance

    # ctx has shape (U, N), ctxt (N, U)
    ctxt = zeroctx.T  # smart trick taking advantage of numpy magic
    ctxt['src_id'] = src.id

    # setting rupture parameters
    for par in ruptparams:
        if par == 'mag':
            ctxt[par] = mag
        elif par == 'occurrence_rate':
            ctxt[par] = mrate * planar.wlr[:, 2]  # shape U-> (N, U)
        elif par == 'width':
            ctxt[par] = planar.wlr[:, 0]
        elif par == 'strike':
            ctxt[par] = planar.sdr[:, 0]
        elif par == 'dip':
            ctxt[par] = planar.sdr[:, 1]
        elif par == 'rake':
            ctxt[par] = planar.sdr[:, 2]
        elif par == 'ztor':  # top edge depth
            ctxt[par] = planar.corners[:, 2, 0]
        elif par == 'zbot':  # bottom edge depth
            ctxt[par] = planar.corners[:, 2, 3]
        elif par == 'hypo_lon':
            ctxt[par] = planar.hypo[:, 0]
        elif par == 'hypo_lat':
            ctxt[par] = planar.hypo[:, 1]
        elif par == 'hypo_depth':
            ctxt[par] = planar.hypo[:, 2]

    if cmaker.fewsites or closest_keys:
        zeroctx['clon'] = closest[0]
        zeroctx['clat'] = closest[1]
        zeroctx['cdep'] = closest[2]

    # setting site parameters
    for par in siteparams:
        zeroctx[par] = sites.array[par]  # shape N-> (U, N)
    if hasattr(tom, 'get_pmf'):  # NegativeBinomialTOM
        # read Probability Mass Function from model and reshape it
        # into predetermined shape of probs_occur
        # NB: in case_79 zeroctx['probs_occur'] has shape (2, 1, 10)
        # where (2, 1) = (len(planar), len(sites))
        pmf = tom.get_pmf(planar.wlr[:, 2] * mrate)
        zeroctx['probs_occur'] = pmf[:, numpy.newaxis, :]

    return zeroctx.flatten()  # shape N*U


def genctxs_Pp(src, sitecol, cmaker, psdists=()):
    """
    Context generator for point sources and collapsed point sources.
    Yields pairs (ks, ctx), being ks the indices of the pointsource
    distances `psdists` (sorted, by default the one of the cmaker)
    for which the context array is valid
    """
    psdists = psdists or [cmaker.pointsource_distance]
    dd = cmaker.defaultdict.copy()
    tom = getattr(src, 'temporal_occurrence_model', None)

    if tom and isinstance(tom, NegativeBinomialTOM):
        dd['probs_occur'] = numpy.zeros_like(NegativeBinomialTOM.x)
    else:
        dd['probs_occur'] = numpy.zeros(0)

    builder = RecordBuilder(**dd)
    siteparams = [par for par in sitecol.array.dtype.names if par in dd]
    ruptparams = cmaker.REQUIRES_RUPTURE_PARAMETERS | {'occurrence_rate'}

    mrate = dict(src.get_annual_occurrence_rates())
    mfactor = 1.
    if hasattr(src, 'mag_rates'):  # see round_sources
        mfactor = len(mrate) / len(src.mag_rates)
        mrate = src.mag_rates
    for ks, magi, mag, magdist, planars, sites in _sextets(
            cmaker, src, sitecol, psdists):
        if not planars:
            continue
        elif len(planars) > 1:  # when using ps_grid_spacing, case_43
            # CollapsedPointSource.get_planar() has already normalized each
            # source block by its own magnitude rate.
            pla = numpy.concatenate(planars).view(numpy.recarray)
        else:
            pla = planars[0]
        batched = isinstance(mag, numpy.ndarray)
        rate = numpy.array([mrate[m] for m in mag]) if batched else mrate[mag]
        # building contexts
        with cmaker.ctx_mon:
            ctx = _get_ctx_planar(cmaker, builder, mag, rate, magi,
                                  pla, sites, src, tom, siteparams,
                                  ruptparams)
        if batched:
            magdist = numpy.repeat(magdist, len(sites))
            cmaker.ctx_mon.counts += len(mag) - 1
        ctxt = ctx[ctx.rrup < magdist]
        if getattr(src, 'count_nogrid', False):
            cmaker.cfactor[2] += len(ctxt) * mfactor
        if mfactor > 1:  # estimate of the contexts removed
            cmaker.cfactor[1] += len(ctxt) * (mfactor - 1)
        if len(ctxt):
            yield ks, ctxt


def estimate_nctxs(cmaker, srcs, sitecol):
    """
    Fast estimate of the number of contexts generated by point sources
    (see genctxs_Pp). For each magnitude a source generates a context for
    each site within the magnitude distance, plus nphc - 1 contexts for
    each site within the pointsource distance, being nphc the number of
    nodal planes times the number of hypocenters. The rupture distances
    are approximated with the distances from the source location, so that
    the number of pairs (source, site) within a distance is computed with
    SiteCollection.count_close for each group of sources with the same
    magnitudes and rupture radii, reusing the site collection's KDTree.

    :returns: the estimated number of contexts, an integer
    """
    groups = {}
    for src in srcs:
        mags = tuple(mag for mag, _rate in src.get_annual_occurrence_rates())
        nphc = src.count_num_nphc()
        # With one rupture per magnitude, close and far sites use it alike.
        radii = (() if nphc == 1 else
                 tuple(src._get_rupture_projection_radii()))
        key = (nphc, mags, radii)
        groups.setdefault(key, []).append(src)
    fewsites = len(sitecol.complete) <= cmaker.max_sites_disagg
    nctxs = 0
    for (nphc, mags, radii), group in groups.items():
        mesh = Mesh.from_points_list([src.location for src in group])
        magdist = {mag: cmaker.maximum_distance(mag) for mag in mags}
        previous_mdist = None
        if nphc > 1:
            radii = _get_switching_radii(radii, magdist)
        for m, mag in enumerate(mags):
            mdist = magdist[mag]
            if mdist <= 0:  # also excludes magnitudes outside the range
                continue
            # Constant integration distances are common across magnitudes.
            if mdist != previous_mdist:
                mcnt = sitecol.count_close(mesh, mdist)
                previous_mdist = mdist
            if nphc == 1:
                nctxs += mcnt.sum()
                continue
            psdist = group[0].get_psdist(
                m, mag, cmaker.pointsource_distance, magdist, radii)
            # Count pairs within the magnitude and pointsource distances.
            pcnt = (mcnt if psdist >= mdist else
                    sitecol.count_close(mesh, psdist))
            if fewsites:  # the close and far sites are not separated
                nctxs += (mcnt * numpy.where(pcnt > 0, nphc, 1)).sum()
            else:
                nctxs += mcnt.sum() + (nphc - 1) * pcnt.sum()
    return int(nctxs)


def count_psdist(srcs, sf, cmaker):
    """
    Estimate the contexts that the point sources would generate with the
    pointsource_distance of the user and with PSD_EXACT.

    :returns: a dictionary with the two estimates
    """
    psdist = estimate_nctxs(cmaker, srcs, sf.sitecol)
    exact = estimate_nctxs(cmaker.copy(pointsource_distance=PSD_EXACT),
                           srcs, sf.sitecol)
    return {'psdist_ctxs': int(psdist * sf.multiplier),
            'exact_ctxs': int(exact * sf.multiplier)}
