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
"""Evaluation of conditional GMPEs and their base predictions."""

import numpy as np

from openquake.hazardlib.gsim.base import registry
from openquake.hazardlib.imt import from_string


def compute_imts_subset(gmpe, ctx_copy, imts, imts_comp, mean, sig, tau, phi):
    """
    Compute a subset of IMTs and fill their rows in the output arrays.

    The indirect AvgSA GMPEs use this for the non-AvgSA IMTs requested
    alongside AvgSA in the same calculation.
    """
    # Need to map original order of IMTs for reordering
    imts_map = {imt: i for i, imt in enumerate(imts)}

    # Compute the original mean and std devs for required IMTs
    shp = (len(imts_comp), len(ctx_copy))
    mean_t, sig_t, tau_t, phi_t = (
        np.zeros(shp), np.zeros(shp), np.zeros(shp), np.zeros(shp))
    gmpe.compute(
        ctx_copy, imts_comp, mean_t, sig_t, tau_t, phi_t)

    # For instance in test case_90 one has
    # imts_map = {PGA: 0, PGV: 1, IA: 2, SA(0.2): 3, SA(1.0): 4}
    # and imts_base = {SA(1.0), SA(0.2), PGA}
    # then `m` takes the values [4, 3, 0] for `idx` in [0, 1, 2]
    for idx, imt in enumerate(imts_comp):
        m = imts_map[imt]
        mean[m] = mean_t[idx]
        sig[m] = sig_t[idx]
        tau[m] = tau_t[idx]
        phi[m] = phi_t[idx]


class ConditionalGMPE:
    """Compute conditioning inputs and replace selected IMT predictions."""

    def __init__(self, gmpe, options):
        self.gmpe = gmpe
        self.base_types = gmpe.DEFINED_FOR_INTENSITY_MEASURE_TYPES
        self.base_names = {imt.__name__ for imt in self.base_types}
        self.models = {}
        for imt_name, config in options.items():
            [(model_name, kw)] = config["gmpe"].items()
            model = registry[model_name](**kw)
            if not model.conditional or not hasattr(model, "REQUIRES_IMTS"):
                raise ValueError(
                    f"{model_name} must be a conditional GMPE with "
                    f"REQUIRES_IMTS to predict {imt_name}")
            imt = from_string(imt_name)
            if not any(cls.__name__ == imt.name for cls in
                       model.DEFINED_FOR_INTENSITY_MEASURE_TYPES):
                raise ValueError(f"{model_name} does not support {imt}")
            missing = [imt for imt in model.REQUIRES_IMTS
                       if imt.name not in self.base_names]
            if missing:
                raise ValueError(
                    f"{gmpe} cannot provide {missing} to {model_name}")
            self.models[imt] = model
        self.required_imts = sorted({imt for model in self.models.values()
                                     for imt in model.REQUIRES_IMTS})
        names = {imt.name for imt in self.models}
        self.imt_types = self.base_types | {
            cls for model in self.models.values() for cls in
            model.DEFINED_FOR_INTENSITY_MEASURE_TYPES if cls.__name__ in names}

    def compute_base(self, ctx, imts, mean_stds):
        """Fill base outputs and return raw predictions for conditioning."""
        # Compute the conditioning IMTs and the supported output IMTs together.
        # Some jobs request conditional outputs only (e.g. classical/case_09).
        imts_base = [imt for imt in imts if imt.name in self.base_names]
        required = list(dict.fromkeys(self.required_imts + imts_base))
        predictions = np.zeros((4, len(required), len(ctx)))
        self.gmpe.compute(ctx, required, *predictions)
        positions = {imt: m for m, imt in enumerate(required)}
        for m, imt in enumerate(imts):
            if imt in positions:
                for target, values in zip(mean_stds, predictions):
                    target[m] = values[positions[imt]]

        # The conditional model may need the underlying GMPE itself when
        # the conditioning period depends on the context.
        base = {"base": self.gmpe}
        for imt in self.required_imts:
            base[imt.string] = dict(zip(
                ("mean", "sig", "tau", "phi"), predictions[:, positions[imt]]))
        return base

    def override_mean_stds(self, ctx, imt, mean_stds, base):
        """Replace the prediction for a configured IMT."""
        model = self.models.get(imt)
        if model is not None:
            for target, values in zip(mean_stds, model.compute(ctx, base)):
                target[:] = values
