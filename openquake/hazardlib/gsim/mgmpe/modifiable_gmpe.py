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
Module :mod:`openquake.hazardlib.mgmpe.modifiable_gmpe` implements
:class:`~openquake.hazardlib.mgmpe.ModifiableGMPE`
"""

from dataclasses import dataclass, replace
from functools import partial
from inspect import signature
from typing import Callable

import numpy as np
from openquake.hazardlib.imt import PGA, from_string
from openquake.hazardlib.gsim.base import GMPE, registry, CoeffsTable
from openquake.hazardlib.const import StdDev
from openquake.hazardlib.gsim.backbone import dump_gsim_toml
from openquake.hazardlib.gsim.mgmpe.conditional_gmpe import (
    ConditionalGMPE, compute_imts_subset as compute_imts_subset)

# Site terms imports
from openquake.hazardlib.gsim.mgmpe.nrcan15_site_term import (
    NRCan15SiteTerm, BA08_AB06)
from openquake.hazardlib.gsim.chiou_youngs_2014 import ChiouYoungs2014
from openquake.hazardlib.gsim.mgmpe.cy14_site_term import _get_cy14_site_term
from openquake.hazardlib.gsim.mgmpe.ba08_site_term import _get_ba08_site_term
from openquake.hazardlib.gsim.mgmpe.bssa14_site_term import (
    _get_bssa14_site_term)
from openquake.hazardlib.gsim.mgmpe import swiss_amplification

# Basin terms imports
from openquake.hazardlib.gsim.mgmpe.cb14_basin_term import _get_cb14_basin_term
from openquake.hazardlib.gsim.mgmpe.m9_basin_term import _apply_m9_basin_term

# CEUS 2020 site term imports
from openquake.hazardlib.gsim.nga_east import (
    TAU_EXECUTION, get_phi_ss, TAU_SETUP, PHI_SETUP, get_tau_at_quantile,
    get_phi_ss_at_quantile)
from openquake.hazardlib.gsim.usgs_ceus_2019 import get_stewart_2019_phis2s

from openquake.hazardlib.gsim.mgmpe.stewart2020 import (
    stewart2020_linear_scaling)
from openquake.hazardlib.gsim.mgmpe.hashash2020 import (
    hashash2020_non_linear_scaling)


def nrcan15_site_term(ctx, imt, mean_stds, kind):
    """
    This function adds the NRCan15 site term to GMMs requiring it
    """
    C = NRCan15SiteTerm.COEFFS_BA08[imt]
    C2 = NRCan15SiteTerm.COEFFS_AB06r[imt]
    exp_mean = np.exp(mean_stds[0])
    fa = BA08_AB06(kind, C, C2, ctx.vs30, imt, exp_mean)
    mean_stds[0][:] = np.log(exp_mean * fa)


@dataclass(frozen=True)
class CEUS2020SiteTerm:
    """
    Apply the Stewart et al. (2020; EQS) site term referenced to 760 m/s.

    :param wimp:
        The 'wimp' factor in eq. 5 of Stewart et al. (2020)
    :param ref_vs30:
        The reference Vs30 value
    :param usgs:
        If True, use the US 2023 NSHM variant of the site term: the USGS
        F760 coefficients in the linear Stewart et al. (2020) scaling AND
        the US 2023 NSHM form of the Hashash et al. (2020) nonlinear
        term (0.5*f4 + 0.5*f4_mod averaging in use since the US 2023
        NSHM release, plus the Vs30 floor at 200 m/s and PGA-rock cap at
        1.0 g adopted by the US 2023 NSHM revisions in Powers et al.
        (Earthquake Spectra, 2026)).
    """
    wimp: float
    ref_vs30: float
    usgs: bool = False

    def bind_reference_pga(self, gmpe, ctx):
        """Bind reference PGA once for all IMTs at these sites."""
        # CEUS uses its own reference Vs30 for PGA, independently of
        # the reference Vs30 used for the other backbone predictions.
        rock = ctx.copy()
        rock.vs30 = self.ref_vs30
        ref = np.zeros((4, 1, len(ctx)))
        gmpe.compute(rock, (PGA(),), *ref)
        return partial(self.apply, ref_pga=np.exp(ref[0, 0]))

    def apply(self, ctx, imt, mean_stds, ref_pga):
        """Add linear and nonlinear site terms to the mean."""
        slin = stewart2020_linear_scaling(imt, ctx.vs30, self.wimp, self.usgs)
        snlin = hashash2020_non_linear_scaling(
            imt, ctx.vs30, ref_pga, self.ref_vs30, usgs=self.usgs)
        mean_stds[0][:] += slin + snlin


def cy14_site_term(ctx, imt, mean_stds):
    """
    This function adds the CY14 site term to GMMs requiring it.
    """
    C = ChiouYoungs2014.COEFFS[imt]
    # The reference mean must be in natural log units.
    fa = _get_cy14_site_term(C, ctx.vs30, mean_stds[0])
    mean_stds[0][:] += fa


def ba08_site_term(ctx, imt, mean_stds):
    """
    This function adds the BA08 site term to GMMs requiring it.
    """
    mean_stds[0][:] += _get_ba08_site_term(imt, ctx)


def bssa14_site_term(ctx, imt, mean_stds):
    """
    This function adds the BSSA14 site term to GMMs requiring it.
    """
    mean_stds[0][:] += _get_bssa14_site_term(imt, ctx)


def apply_swiss_amplification(ctx, imt, mean_stds):
    """
    Adds the Swiss amplfactor to the log mean.
    """
    mean_stds[0][:] += ctx.amplfactor


def apply_swiss_amplification_sa(ctx, imt, mean_stds):
    """
    Legacy Swiss SA amplification at 0.3 and 0.6 s with intra-event correction.
    """
    swiss_amplification._apply_swiss_amplification_sa(ctx, imt, *mean_stds)


def apply_swiss_site_specific_amplification_sa(
        ctx, imt, mean_stds,
        periods=swiss_amplification.SWISS_SITE_SPECIFIC_PERIODS):
    """
    Applies supplied natural-log site corrections at selected SA periods.
    """
    swiss_amplification._apply_swiss_site_specific_amplification_sa(
        ctx, imt, *mean_stds, periods)


def cb14_basin_term(ctx, imt, mean_stds):
    """
    This function adds the CB14 basin term to GMMs requiring it.
    """
    mean_stds[0][:] += _get_cb14_basin_term(imt, ctx)


def m9_basin_term(ctx, imt, mean_stds):
    """
    This function applies the M9 basin adjustment
    """
    _apply_m9_basin_term(ctx, imt, mean_stds[0])


# ################ FUNCTIONS MODIFYING mean_stds ################## #


def sigma_model_alatik2015(ctx, imt, mean_stds,
                           ergodic, tau_model, phi_ss_coetab, tau_coetab):
    """
    This function uses the sigma model of Al Atik (2015) as the standard
    deviation of a specified GMPE
    """
    _, sig, out_tau, out_phi = mean_stds
    phi = get_phi_ss(imt, ctx.mag, phi_ss_coetab)
    if ergodic:
        phi_s2s = get_stewart_2019_phis2s(imt, ctx.vs30)
        phi = np.sqrt(phi ** 2. + phi_s2s ** 2.)
    tau = TAU_EXECUTION[tau_model](imt, ctx.mag, tau_coetab)
    sig[:] = np.sqrt(tau ** 2. + phi ** 2.)
    out_tau[:] = tau
    out_phi[:] = phi


def alatik2015_setup(ergodic=True, tau_model="global", phi_model="global",
                    tau_quantile=None, phi_ss_quantile=None):
    """
    Resolve tau and single-station phi coefficient tables at the requested
    quantiles for the Al Atik (2015) sigma model.
    """
    tau = TAU_SETUP[tau_model]
    # Tau coefficients are a dict, while phi uses a CoeffsTable.
    return dict(
        ergodic=ergodic, tau_model=tau_model,
        tau_coetab=get_tau_at_quantile(tau["MEAN"], tau["STD"], tau_quantile),
        phi_ss_coetab=get_phi_ss_at_quantile(
            PHI_SETUP[phi_model], phi_ss_quantile))


def add_between_within_stds(ctx, imt, mean_stds, with_betw_ratio):
    """
    This adds the between and within standard deviations to a model which has
    only the total standard deviation. This function requires a ratio between
    the within-event standard deviation and the between-event one.

    :param with_betw_ratio:
        The ratio between the within and between-event standard deviations
    """
    _, sig, tau, phi = mean_stds
    tau[:] = (sig**2 / (1 + with_betw_ratio**2))**0.5
    phi[:] = with_betw_ratio * tau


def set_between_epsilon(ctx, imt, mean_stds, epsilon_tau):
    """
    :param epsilon_tau:
        the epsilon value used to constrain the between event variability
    """
    mean, sig, tau, phi = mean_stds
    # index for the between event standard deviation
    mean[:] += epsilon_tau * tau

    # set between event variability to 0
    tau[:] = 0

    # set total variability equal to the within-event one
    sig[:] = phi


def scale_median(ctx, imt, mean_stds, scaling_factor):
    """Scale the median in linear space by a scalar or IMT-dependent factor."""
    if isinstance(scaling_factor, CoeffsTable):
        scaling_factor = scaling_factor[imt]["scaling_factor"]
    mean_stds[0][:] += np.log(scaling_factor)


def scale_total_sigma(ctx, imt, mean_stds, scaling_factor):
    """Scale total sigma by a scalar or IMT-dependent factor."""
    _, sig, _, _ = mean_stds
    if isinstance(scaling_factor, CoeffsTable):
        scaling_factor = scaling_factor[imt]["scaling_factor"]
    sig[:] *= scaling_factor


def set_fixed_total_sigma(ctx, imt, mean_stds, total_sigma):
    """
    Sets the total standard deviations to a fixed value per IMT
    :param total_sigma:
        IMT-dependent total standard deviation as a CoeffsTable
    """
    _, sig, _, _ = mean_stds
    sig[:] = total_sigma[imt]["total_sigma"]


def _std_with_delta(std, delta, name, imt):
    # A negative delta subtracts variance in quadrature.
    variance = std**2 + np.sign(delta) * delta**2
    if np.any(variance < 0) or np.any(np.isnan(variance)):
        raise ValueError(
            f"delta={delta} gives invalid {name} variance for {imt} "
            f"(minimum {variance.min():.6f})")
    return np.sqrt(variance)


def add_delta_to_std(component, name, ctx, imt, mean_stds, delta):
    """Add or remove a standard deviation component in quadrature."""
    _, sig, tau, phi = mean_stds
    if isinstance(delta, dict):
        delta = delta[imt.string]
    target = mean_stds[component]
    target[:] = _std_with_delta(target, delta, name, imt)
    # Rebuild total sigma when a between- or within-event component changes.
    if component != 1:
        sig[:] = np.sqrt(tau**2 + phi**2)


def set_total_std_as_tau_plus_delta(ctx, imt, mean_stds, delta):
    """
    :param delta:
        A delta std e.g. a phi SS to be combined with between std, tau.
    """
    _, sig, tau, _ = mean_stds
    sig[:] = _std_with_delta(tau, delta, "tau", imt)


def _dict_to_coeffs_table(input_dict, name):
    """
    Transform a dictionary of parameters organised by IMT into a
    coefficient table
    """
    coeff_dict = {from_string(k): {name: input_dict[k]} for k in input_dict}
    return {name: CoeffsTable.fromdict(coeff_dict)}


@dataclass(frozen=True)
class Adjustment:
    """
    Configuration for a function that updates computed predictions.

    For example, bind a median scaling factor for each IMT::

        spec = ADJUSTMENTS['set_scale_median_vector']
        adj = spec.bind(
            {'scaling_factor': {'PGA': 1.2, 'SA(1.0)': 1.1}})
        adj.apply(ctx, imts, mean_stds)

    ``bind`` converts the factors to a coefficient table. The bound
    function uses the factor for ``imt`` to update its log mean in place.
    The configured adjustment also records the required site parameters.
    """

    apply_imt: Callable
    site_params: tuple | Callable = ()
    rup_params: tuple = ()
    dist_params: tuple = ()
    requires_stddevs: tuple = ()
    provides_stddevs: tuple = ()
    advertise_stddevs: bool = True
    coefficients: str = ''
    prepare_options: Callable | None = None
    rock_vs30: float = 0.
    branch_scaling: bool = False

    def bind(self, options):
        """Prepare coefficients and bind configuration before computation."""
        # Prepare arguments once for apply_imt, such as Al Atik's tau and
        # phi coefficient tables, which are reused across IMTs.
        if self.prepare_options is not None:
            options = self.prepare_options(**options)
        coefficients = options.get(self.coefficients)
        if self.coefficients and isinstance(coefficients, dict):
            table = _dict_to_coeffs_table(coefficients, self.coefficients)
            options = {**options, **table}
        # Use a callable when the required site fields depend on options,
        # such as the periods selected for Swiss site amplification.
        site_params = (self.site_params(options) if callable(self.site_params)
                       else self.site_params)
        signature(self.apply_imt).bind(
            ctx=None, imt=None, mean_stds=None, **options)
        return replace(self, apply_imt=partial(self.apply_imt, **options),
                       site_params=site_params)

    def apply(self, ctx, imts, mean_stds):
        """Update the predictions for each IMT."""
        for imt, ms in zip(imts, zip(*mean_stds)):
            self.apply_imt(ctx, imt, ms)


INTER = StdDev.INTER_EVENT
INTRA = StdDev.INTRA_EVENT
COMPONENTS = (INTER, INTRA)
ALL_STDDEVS = (StdDev.TOTAL, *COMPONENTS)
ADJUSTMENTS = {
    'ba08_site_term': Adjustment(
        ba08_site_term, site_params=('vs30',), rup_params=('rake',),
        dist_params=('rjb',), rock_vs30=760.),
    'bssa14_site_term': Adjustment(
        bssa14_site_term, site_params=('vs30',), rup_params=('rake',),
        dist_params=('rjb',), rock_vs30=760.),
    'cy14_site_term': Adjustment(
        cy14_site_term, site_params=('vs30',), rock_vs30=1130.),
    'nrcan15_site_term': Adjustment(
        nrcan15_site_term, site_params=('vs30',), rock_vs30=760.),
    'cb14_basin_term': Adjustment(
        cb14_basin_term, site_params=('vs30', 'z2pt5')),
    'm9_basin_term': Adjustment(m9_basin_term, site_params=('z2pt5',)),
    'apply_swiss_amplification': Adjustment(
        apply_swiss_amplification, site_params=('amplfactor',)),
    'apply_swiss_amplification_sa': Adjustment(
        apply_swiss_amplification_sa, site_params=tuple(
            field for period in (0.3, 0.6) for field in
            swiss_amplification.SWISS_SITE_SPECIFIC_FIELDS[period])),
    'apply_swiss_site_specific_amplification_sa': Adjustment(
        apply_swiss_site_specific_amplification_sa, requires_stddevs=(INTER,),
        site_params=swiss_amplification.site_specific_params),
    'sigma_model_alatik2015': Adjustment(
        sigma_model_alatik2015, rup_params=('mag',),
        provides_stddevs=ALL_STDDEVS, advertise_stddevs=False,
        prepare_options=alatik2015_setup,
        site_params=lambda opts: ('vs30',) if opts['ergodic'] else ()),
    'add_between_within_stds': Adjustment(
        add_between_within_stds, provides_stddevs=ALL_STDDEVS),
    'set_between_epsilon': Adjustment(
        set_between_epsilon, requires_stddevs=COMPONENTS),
    'set_total_std_as_tau_plus_delta': Adjustment(
        set_total_std_as_tau_plus_delta, requires_stddevs=(INTER,)),
    'set_scale_median_scalar': Adjustment(scale_median, branch_scaling=True),
    'set_scale_median_vector': Adjustment(
        scale_median, coefficients='scaling_factor', branch_scaling=True),
    'set_scale_total_sigma_scalar': Adjustment(
        scale_total_sigma, branch_scaling=True),
    'set_scale_total_sigma_vector': Adjustment(
        scale_total_sigma, coefficients='scaling_factor', branch_scaling=True),
    'set_fixed_total_sigma': Adjustment(
        set_fixed_total_sigma, coefficients='total_sigma'),
}
for _component, _name in enumerate(('total', 'tau', 'phi'), 1):
    _requires = () if _name == 'total' else COMPONENTS
    for _form in ('scalar', 'vector'):
        ADJUSTMENTS[f'add_delta_to_{_name}_std_{_form}'] = Adjustment(
            partial(add_delta_to_std, _component, _name),
            requires_stddevs=_requires)


def _build_adjustments(mgmpe, options):
    gmpe = mgmpe.gmpe
    if ('apply_swiss_amplification_sa' in options and
            'apply_swiss_site_specific_amplification_sa' in options):
        raise ValueError('Swiss and Swiss site-specific SA amplification '
                         'cannot be applied together')

    adjustments = []
    available = mgmpe.DEFINED_FOR_STANDARD_DEVIATION_TYPES
    for name, config in options.items():
        if name == 'conditional_gmpe':
            conditional = mgmpe.conditional_model = ConditionalGMPE(
                gmpe, config)
            mgmpe.DEFINED_FOR_INTENSITY_MEASURE_TYPES = conditional.imt_types
            for model in conditional.models.values():
                for attr in ('REQUIRES_SITES_PARAMETERS',
                             'REQUIRES_RUPTURE_PARAMETERS',
                             'REQUIRES_DISTANCES', 'REQUIRES_ATTRIBUTES'):
                    required = getattr(mgmpe, attr) | getattr(model, attr)
                    setattr(mgmpe, attr, required)
            adjustments.append(conditional)
            continue
        if name == 'ceus2020_site_term':
            mgmpe.REQUIRES_SITES_PARAMETERS |= {'vs30'}
            mgmpe.rock_vs30 = max(mgmpe.rock_vs30, 760.)
            adjustments.append(CEUS2020SiteTerm(**config))
            continue
        try:
            spec = ADJUSTMENTS[name]
        except KeyError:
            raise ValueError(f'Unknown {name!r} in ModifiableGMPE') from None
        adj = spec.bind(config)
        # All site terms share the backbone. CY14 uses 1130 m/s even when
        # combined with site terms that ordinarily use 760 m/s.
        mgmpe.rock_vs30 = max(mgmpe.rock_vs30, adj.rock_vs30)
        for stddev in adj.requires_stddevs:
            if stddev not in available:
                raise ValueError(f'{gmpe} does not have {stddev} std '
                                 f'when applying {name}')
        provided = frozenset(adj.provides_stddevs)
        available = available | provided
        # Al Atik makes components available to the following adjustments.
        # Preserve job-level with_betw_ratio behavior for total-only models.
        if adj.advertise_stddevs:
            mgmpe.DEFINED_FOR_STANDARD_DEVIATION_TYPES |= provided
        mgmpe.REQUIRES_SITES_PARAMETERS |= set(adj.site_params)
        mgmpe.REQUIRES_RUPTURE_PARAMETERS |= set(adj.rup_params)
        mgmpe.REQUIRES_DISTANCES |= set(adj.dist_params)
        adjustments.append(adj)
    return tuple(adjustments)


class ModifiableGMPE(GMPE):
    """Configure an underlying GMPE and an ordered sequence of adjustments."""

    REQUIRES_SITES_PARAMETERS = set()
    REQUIRES_DISTANCES = set()
    REQUIRES_RUPTURE_PARAMETERS = set()
    DEFINED_FOR_INTENSITY_MEASURE_TYPES = set()
    DEFINED_FOR_INTENSITY_MEASURE_COMPONENT = ''
    DEFINED_FOR_STANDARD_DEVIATION_TYPES = {StdDev.TOTAL}
    DEFINED_FOR_TECTONIC_REGION_TYPE = ''
    DEFINED_FOR_REFERENCE_VELOCITY = None

    central_key_exclusions = frozenset(
        name for name, spec in ADJUSTMENTS.items() if spec.branch_scaling)

    def __init__(self, gmpe, **options):
        [(gmpe_name, kw)] = gmpe.items()
        self.gmpe = registry[gmpe_name](**kw)
        self.gmpe._toml = dump_gsim_toml(gmpe)
        if hasattr(self.gmpe, 'gmpe_table'):
            self.gmpe_table = self.gmpe.gmpe_table
        self.set_parameters()
        self.share_central = self.central_key_exclusions.issuperset(options)
        self.conditional_model = None
        self.rock_vs30 = 0.
        self.adjustments = _build_adjustments(self, options)

    def compute_adj(self, ctx: np.recarray, imts, mean_stds):
        """Compute the base predictions before applying output adjustments."""
        if self.rock_vs30:
            ctx = ctx.copy()
            ctx.vs30 = self.rock_vs30
        if self.conditional_model is not None:
            return self.conditional_model.compute_base(ctx, imts, mean_stds)
        self.gmpe.compute(ctx, imts, *mean_stds)
        return {}

    def apply_adj(self, ctx, imts, mean_stds, adj):
        """Apply each adjustment to all its IMTs in declaration order."""
        for adjustment in self.adjustments:
            if isinstance(adjustment, CEUS2020SiteTerm):
                adjustment = Adjustment(
                    adjustment.bind_reference_pga(self.gmpe, ctx))
            elif isinstance(adjustment, ConditionalGMPE):
                adjustment = Adjustment(
                    apply_imt=partial(adjustment.override_mean_stds, base=adj))
            adjustment.apply(ctx, imts, mean_stds)
