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

"""Estimate source processing costs for preclassical task balancing."""

import time
import numpy

from openquake.hazardlib.contexts.point import count_levels, use_levels
from openquake.hazardlib.gsim.backbone import group_gsims
from openquake.hazardlib.source.simple_fault import mesh_factor

EPS = 1E-3

#: How many (rupture, site) pairs are as expensive as a single surviving
#: context, i.e. how much a discarded pair costs with respect to a context
#: on which the GSIMs are actually evaluated. Determined heuristically
#: from the @slowtask in oq-risk-tests
PAIR_COST = 20.


#: Cost of each additional GSIM of a group sharing a central computation,
#: relative to an ordinary GSIM: the central computation is done once per
#: group (see GsimComputer.get_mean_stds), while each GSIM still applies
#: its adjustments and computes its PoEs. Determined from the times of the
#: source groups in the mosaic models: with .25 the weights of the groups
#: become nearly proportional to their times in USA (the CEUS model has 62
#: GSIMs and 2 central computations) and much more proportional in ALS
SHARED_COST = .25


def num_eff_gsims(gsims):
    """
    :param gsims: a list of GSIMs
    :returns: the effective number of GSIMs, used in the source weights

    The GSIMs of a group sharing a central computation count as one GSIM,
    plus SHARED_COST for each other GSIM in the group. For instance two
    branches of KothaEtAl2020ESHM20 differing only by sigma_mu_epsilon
    count as 1.25, while a GSIM alone in its group counts as 1:

    >>> from openquake.hazardlib.gsim.kotha_2020 import KothaEtAl2020ESHM20
    >>> from openquake.hazardlib.gsim.boore_2014 import BooreEtAl2014
    >>> num_eff_gsims([KothaEtAl2020ESHM20(sigma_mu_epsilon=-1.35563),
    ...                KothaEtAl2020ESHM20(sigma_mu_epsilon=1.35563),
    ...                BooreEtAl2014()])
    2.25
    """
    singles, groups = group_gsims(gsims)
    ncentral = len(singles) + len(groups)  # computations done in full
    return ncentral + SHARED_COST * (len(gsims) - ncentral)


def estimate_weight(cmaker, src, srcfilter):
    """
    :param cmaker: the ContextMaker for this source
    :param src: a source object
    :param srcfilter: a SourceFilter instance
    :returns: an estimate of the CPU cost of processing the source
    """
    t0 = time.time()
    # NB: nsites is set in preclassical by a different criterion for
    # the point sources (distance to the location), so it must not be
    # removed: get_close_sites may return sites for a discarded source
    if src.nsites == 0:  # was discarded by the prefiltering
        return EPS
    sites = srcfilter.get_close_sites(src)
    if sites is None:
        # may happen for CollapsedPointSources
        return EPS
    src.nsites = len(sites)
    if src.bysrc_unc:
        # NB: the sources modified by the uncertainties are not
        # split here but in classical, after modifying them;
        # generating all their contexts now would be expensive and
        # useless. Since each source is processed once per set of
        # realizations with different uncertainties, the cost is
        # proportional to the number of sets
        C = src.num_ruptures * src.nsites * len(src.get_ts_sets())
    elif use_levels(src, cmaker):
        C = count_levels(src, sites, cmaker)
    elif src.code in b'pP':  # no subsampling
        C = sum(len(ctx) for ctx in cmaker.get_ctxs(src, sites))
    else:
        # the faults reduce the ruptures by about step ** 2, so about
        # 500 ruptures are sampled for the big ones (step > 5)
        step = max(5, int(numpy.sqrt(src.num_ruptures / 500)))
        C = sum(len(ctx) for ctx in cmaker.get_ctxs(src, sites, step=step))
        # compensate the subsampling of the ruptures with the actual
        # ratio between all the ruptures and the sampled ones
        if C:  # then src.num_sampled > 0
            C *= src.num_ruptures / src.num_sampled
    src.dt = time.time() - t0
    if not C:
        return EPS
    N = len(srcfilter.sitecol.complete)
    src.nctxs = C * srcfilter.multiplier
    # used to size the tiles in _collapse_by_mag
    src.ctx_frac = min(C / (src.num_ruptures * src.nsites), 1.)
    # NB: a collapsed point source with thousands of ruptures and
    # a couple of surviving contexts is much more expensive than
    # its nctxs suggests. The number of pairs is the relevant
    # quantity, discounted by PAIR_COST
    pairs = src.num_ruptures * src.nsites * srcfilter.multiplier
    # generating the contexts of pointlike sources is fast
    fac = .333 if src.code in b'pPAM' else 1  # heuristic
    # the GSIMs of the group are evaluated on all the surviving
    # contexts, so their number multiplies the cost of the contexts;
    # the GSIMs sharing a central computation count less, since the
    # central computation is done once per group (see num_eff_gsims)
    weight = (fac * src.nctxs * num_eff_gsims(cmaker.gsims) +
              pairs / PAIR_COST) / N
    if src.code in b'SC':
        # big fault ruptures are expensive, see mesh_factor; the split
        # sources have a single magnitude, so this is exact for them
        mags = [mag for mag, rate in src.get_annual_occurrence_rates()
                if rate]
        weight *= numpy.mean([mesh_factor(src, mag) for mag in mags])
    return weight


def set_weight(cmaker, sources, srcfilter):
    """
    Set the weight attribute on each prefiltered source
    """
    if srcfilter.sitecol is None:
        for src in sources:
            src.weight = EPS
    else:
        for src in sources:
            src.weight = estimate_weight(cmaker, src, srcfilter)
