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
Module :mod:`openquake.hazardlib.mgmp.nrcan15_site_term` implements
:class:`~openquake.hazardlib.mgmpe.NRCan15SiteTerm`
"""

import copy
import math
import numpy as np

from openquake.hazardlib import const
from openquake.hazardlib.gsim.base import CoeffsTable
from openquake.hazardlib.gsim.base import GMPE, registry
from openquake.baselib.general import CallableDict


# Precomputed constants for _log_site_amplification (see below).
# bnl is piecewise linear in log(vs30) through these points and
# constant outside them, so np.interp reproduces equations (13a)-(13d)
# of Boore & Atkinson (2008) in a single call.
_LOG760 = math.log(760.)
_BNL_LOGVS = np.array([math.log(180.), math.log(300.), _LOG760])
_LOG1999 = math.log(1999.)
_LOG2000 = math.log(2000.)
# Nonlinear term (equations 8a-8c): with L = log(pga/0.03) it is
# bnl * g, where g is log(0.06/0.1) for pga<=0.03, cubic in L for
# 0.03<pga<=0.09 and log(pga/0.1) for pga>0.09.  The cubic
# coefficients below are (3*dy-dx)/dx^2 and (dx-2*dy)/dx^3 with
# dx = log(0.09/0.03) and dy = log(0.09/0.06), bnl factored out.
_LOG_A1 = math.log(0.03)
_LOG_A2 = math.log(0.09)
_LOG_01 = math.log(0.1)
_LOG_06 = math.log(0.06 / 0.1)
_DX = math.log(3.)
_DY = math.log(1.5)
_G_C = (3. * _DY - _DX) / _DX ** 2
_G_D = (_DX - 2. * _DY) / _DX ** 3
_LOG_2000_760 = math.log(2000. / 760.)


def _nonlinear_g(logpgar):
    # g(logpgar) such that the nonlinear term is bnl * g; working on
    # log(pgar) directly avoids exp/log round-trips on the ground motion.
    # The cubic branch (with L clipped to [0, dx]) dominates the high
    # branch log(pgar/0.1) up to pga=0.09 -- their difference is
    # (dx-L)^2 * (D*L + log(2)/dx^2) >= 0 on the middle interval --
    # while beyond it the line exceeds the cubic's end value, and
    # before it the line is at most log(0.3) < log(0.6).  Hence the
    # piecewise definition is exactly max(cubic, log(pgar/0.1)).
    L = np.clip(logpgar, _LOG_A1, _LOG_A2)
    L -= _LOG_A1
    g = np.multiply(L, _G_D)
    g += _G_C
    g *= L
    g *= L
    g += _LOG_06
    np.maximum(g, logpgar - _LOG_01, out=g)
    return g


def _log_site_amplification(kind, C, C2, vs30, logpgar):
    # Log of the amplification factor for the whole array at once:
    # linear term blin*log(vs30/760) plus nonlinear term bnl*g.  For
    # vs30>=760 bnl is 0, so the base kind gives blin*log(vs30/760)
    # with vs30>=2000 capped at 1999, while the linear kind replaces it
    # with -log(c)/log(2000/760)*log(vs30/760), vs30 capped at 2000
    # (closed form of the log10 interpolation used previously).
    vs30 = np.atleast_1d(np.asarray(vs30, dtype=float))
    logpgar = np.atleast_1d(np.asarray(logpgar, dtype=float))
    vs30, logpgar = np.broadcast_arrays(vs30, logpgar)
    logvs = np.log(vs30)
    if kind == 'base':
        # as in the original code, only vs30>=2000 is capped (to 1999)
        np.copyto(logvs, _LOG1999, where=vs30 >= 2000.)
    else:
        np.minimum(logvs, _LOG2000, out=logvs)
    logratio = logvs - _LOG760
    bnl = np.interp(logvs, _BNL_LOGVS, [C['b1'], C['b2'], 0.])
    logfa = C['blin'] * logratio
    np.multiply(bnl, _nonlinear_g(logpgar), out=bnl)
    logfa += bnl
    if kind == 'linear':
        slope = -math.log(C2['c']) / _LOG_2000_760
        np.copyto(logfa, slope * logratio, where=logvs > _LOG760)
    return logfa


BA08_AB06 = CallableDict()


@BA08_AB06.add("base")
def BA08_AB06_base(kind, C, C2, vs30, imt, pgar):
    """
    Computes amplification factor similarly to what is done in the 2015
    version of the Canada building code. An initial version of this code
    was kindly provided by Michal Kolaj - Geological Survey of Canada

    :param vs30:
        Can be either a scalar or a :class:`~numpy.ndarray` instance
    :param imt:
        The intensity measure type
    :param pgar:
        The value of hazard on rock (vs30=760). Can be either a scalar or
        a :class:`~numpy.ndarray` instance. Unit of measure is fractions
        of gravity acceleration.
    :return:
        A scalar or a :class:`~numpy.ndarray` instance with the
        amplification factor.
    """
    # vs30 is capped at 1999 m/s for hard rock; see
    # _log_site_amplification for the computation
    logfa = _log_site_amplification(kind, C, C2, vs30, np.log(pgar))
    return np.exp(logfa)


@BA08_AB06.add("linear")
def BA08_AB06_linear(kind, C, C2, vs30, imt, pgar):
    """
    Computes amplification factor using an approach similar to the one used
    for the 2015 Canada Buiding code. Michal Kolaj's help is acknoledged.

    :param vs30:
        an be either a scalar or a :class:`~numpy.ndarray` instance
    :param imt:
        The intensity measure type
    :param pgar:
        The value of hazard on rock (vs30=760). Can be either a scalar or
        a :class:`~numpy.ndarray` instance. Unit of measure is fractions
        of gravity acceleration.
    :return:
        A scalar or a :class:`~numpy.ndarray` instance with the
        amplification factor.
    """
    # vs30 is capped at 2000 m/s for hard rock; see
    # _log_site_amplification for the computation
    logfa = _log_site_amplification(kind, C, C2, vs30, np.log(pgar))
    return np.exp(logfa)


class NRCan15SiteTerm(GMPE):
    """
    Implements a modified GMPE class that can be used to account for local
    soil conditions in the estimation of ground motion.

    :param gmpe_name:
        The name of a GMPE class
    """
    kind = "base"

    # Parameters
    REQUIRES_SITES_PARAMETERS = {'vs30'}
    #: Required distances are set on the underlying gmpe
    REQUIRES_DISTANCES = set()
    REQUIRES_RUPTURE_PARAMETERS = set()
    DEFINED_FOR_INTENSITY_MEASURE_COMPONENT = ''
    DEFINED_FOR_INTENSITY_MEASURE_TYPES = set()
    DEFINED_FOR_STANDARD_DEVIATION_TYPES = {const.StdDev.TOTAL}
    DEFINED_FOR_TECTONIC_REGION_TYPE = ''
    DEFINED_FOR_REFERENCE_VELOCITY = None

    def __init__(self, gmpe_name, **kwargs):
        self.gmpe = registry[gmpe_name](**kwargs)
        self.set_parameters()

        # Check if this GMPE has the necessary requirements
        if not (hasattr(self.gmpe, 'DEFINED_FOR_REFERENCE_VELOCITY') or
                'vs30' in self.gmpe.REQUIRES_SITES_PARAMETERS):
            msg = '{:s} does not use vs30 nor a defined reference velocity'
            raise AttributeError(msg.format(str(self.gmpe)))
        if 'vs30' not in self.gmpe.REQUIRES_SITES_PARAMETERS:
            self.REQUIRES_SITES_PARAMETERS = frozenset(
                self.gmpe.REQUIRES_SITES_PARAMETERS | {'vs30'})

        # Check compatibility of reference velocity
        if hasattr(self.gmpe, 'DEFINED_FOR_REFERENCE_VELOCITY'):
            ok = 760 <= self.gmpe.DEFINED_FOR_REFERENCE_VELOCITY <= 820
            if not ok:
                name = self.gmpe.__class__.__name__
                raise ValueError(f'{name}.DEFINED_FOR_REFERENCE_VELOCITY '
                                 'is not in the range 760..800')

    def compute(self, ctx: np.recarray, imts, mean, sig, tau, phi):
        """
        See :meth:`superclass method
        <.base.GroundShakingIntensityModel.compute>`
        for spec of input and result values.
        """
        # compute mean and standard deviations on rock
        ctx_rock = copy.copy(ctx)
        ctx_rock.vs30 = np.full_like(ctx.vs30, 760.)
        self.gmpe.compute(ctx_rock, imts, mean, sig, tau, phi)
        for m, imt in enumerate(imts):
            C = self.COEFFS_BA08[imt]
            C2 = self.COEFFS_AB06r[imt]
            logfa = _log_site_amplification(
                self.kind, C, C2, ctx.vs30, mean[m])
            mean[m] += logfa

    COEFFS_AB06r = CoeffsTable(sa_damping=5, table="""\
    IMT  c
    pgv  1.230
    pga  0.891
    0.05 0.891
    0.10 1.072
    0.20 1.318
    0.30 1.380
    0.50 1.380
    1.00 1.288
    2.00 1.230
    5.00 1.148
    10.0 1.072
    """)

    COEFFS_BA08 = CoeffsTable(sa_damping=5, table="""\
    IMT     blin    b1      b2
    pgv    -0.60   -0.50   -0.06
    pga    -0.36   -0.64   -0.14
    0.010  -0.36   -0.64   -0.14
    0.020  -0.34   -0.63   -0.12
    0.030  -0.33   -0.62   -0.11
    0.040  -0.31   -0.61   -0.11
    0.050  -0.29   -0.64   -0.11
    0.060  -0.25   -0.64   -0.11
    0.075  -0.23   -0.64   -0.11
    0.090  -0.23   -0.64   -0.12
    0.100  -0.25   -0.60   -0.13
    0.120  -0.26   -0.56   -0.14
    0.150  -0.28   -0.53   -0.18
    0.170  -0.29   -0.53   -0.19
    0.200  -0.31   -0.52   -0.19
    0.240  -0.38   -0.52   -0.16
    0.250  -0.39   -0.52   -0.16
    0.300  -0.44   -0.52   -0.14
    0.360  -0.48   -0.51   -0.11
    0.400  -0.50   -0.51   -0.10
    0.460  -0.55   -0.50   -0.08
    0.500  -0.60   -0.50   -0.06
    0.600  -0.66   -0.49   -0.03
    0.750  -0.69   -0.47   -0.00
    0.850  -0.69   -0.46   -0.00
    1.000  -0.70   -0.44   -0.00
    1.500  -0.72   -0.40   -0.00
    2.000  -0.73   -0.38   -0.00
    3.000  -0.74   -0.34   -0.00
    4.000  -0.75   -0.31   -0.00
    5.000  -0.75   -0.291  -0.00
    7.500  -0.692  -0.247  -0.00
    10.00  -0.650  -0.215  -0.00
    """)


class NRCan15SiteTermLinear(NRCan15SiteTerm):
    """
    Implements a modified GMPE class that can be used to account for local
    soil conditions in the estimation of ground motion.

    This site term issimilar in structure to the
    :class:`openquake.hazardlib.gsim.mgmpe.NRCan15SiteTerm` in the OQengine
    but uses a different scaling of the motion for values of Vs30 greater
    than 760 m/s.

    This implementation follows what suggested in
    http://www.daveboore.com/pubs_online/ab06_gmpes_programs_and_tables.pdf.

    :param gmpe_name:
        The name of a GMPE class
    """
    kind = "linear"

    COEFFS_AB06r = CoeffsTable(sa_damping=5, table="""\
    IMT  c
    pgv  1.230
    pga  0.891
    0.05 0.891
    0.10 1.072
    0.20 1.318
    0.30 1.380
    0.50 1.380
    1.00 1.288
    2.00 1.230
    5.00 1.148
    10.0 1.072
    """)

    COEFFS_BA08 = CoeffsTable(sa_damping=5, table="""\
    IMT     blin    b1      b2
    pgv    -0.60   -0.50   -0.06
    pga    -0.36   -0.64   -0.14
    0.010  -0.36   -0.64   -0.14
    0.020  -0.34   -0.63   -0.12
    0.030  -0.33   -0.62   -0.11
    0.040  -0.31   -0.61   -0.11
    0.050  -0.29   -0.64   -0.11
    0.060  -0.25   -0.64   -0.11
    0.075  -0.23   -0.64   -0.11
    0.090  -0.23   -0.64   -0.12
    0.100  -0.25   -0.60   -0.13
    0.120  -0.26   -0.56   -0.14
    0.150  -0.28   -0.53   -0.18
    0.170  -0.29   -0.53   -0.19
    0.200  -0.31   -0.52   -0.19
    0.240  -0.38   -0.52   -0.16
    0.250  -0.39   -0.52   -0.16
    0.300  -0.44   -0.52   -0.14
    0.360  -0.48   -0.51   -0.11
    0.400  -0.50   -0.51   -0.10
    0.460  -0.55   -0.50   -0.08
    0.500  -0.60   -0.50   -0.06
    0.600  -0.66   -0.49   -0.03
    0.750  -0.69   -0.47   -0.00
    0.850  -0.69   -0.46   -0.00
    1.000  -0.70   -0.44   -0.00
    1.500  -0.72   -0.40   -0.00
    2.000  -0.73   -0.38   -0.00
    3.000  -0.74   -0.34   -0.00
    4.000  -0.75   -0.31   -0.00
    5.000  -0.75   -0.291  -0.00
    7.500  -0.692  -0.247  -0.00
    10.00  -0.650  -0.215  -0.00
    """)
