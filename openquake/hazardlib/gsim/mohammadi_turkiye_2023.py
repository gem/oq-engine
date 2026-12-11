# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2014-2026 GEM Foundation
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
Module exports :class:`Mohammadi2023Turkiye`

Mohammadi et al. (2023) Turkiye ML-based Ground-Motion Model
"""

import os
import csv
import gzip
import numpy as np

from openquake.baselib.onnx import PicklableInferenceSession
from openquake.hazardlib.gsim.base import GMPE
from openquake.hazardlib import const
from openquake.hazardlib.imt import PGA, PGV, SA

# MinMaxScaler parameters (from scx.pkl)
_DATA_MIN = np.array([4.1, 131.0, 0.1, 0.0, 0.0, 0.0], dtype=float)
_DATA_MAX = np.array([7.6, 1380.0, 199.0, 1.0, 1.0, 1.0], dtype=float)

_SCALE = np.array(
    [
        0.17142857142857146,
        0.00048038430744595686,
        0.00301659125188537,
        0.6000000000000001,
        0.6000000000000001,
        0.6000000000000001,],
    dtype=float,)

_MIN = np.array(
    [-0.5028571428571429, 0.13706965572457966, 0.19969834087481148, 0.2, 0.2, 0.2],
    dtype=float,)

# Data directory
_DATA_DIR = os.path.join(
    os.path.dirname(__file__),
    "mohammadi_turkiye_2023_data",)

# Standard deviations file
_STDS_FILE = os.path.join(_DATA_DIR, "stds.csv")

# ONNX model handling (Single bundled model)
_BUNDLED_MODEL_NAME = "mohammadi_turkiye_2023_bundled.onnx.gz"

def _scale_features(X: np.ndarray) -> np.ndarray:
    """
    Apply the *same* feature scaling that was used in training (scx.pkl).

    Parameters
    ----------
    X : np.ndarray, shape (N, 6)
        Columns in the following order:
            [Mw, Vs30, RJB, normal, reverse, strike_slip]

    Returns
    -------
    X_scaled : np.ndarray, shape (N, 6)
        MinMax-scaled features, consistent with the original scx.pkl:

            X_scaled = X * SCALE + MIN

    Notes
    -----
    - All 6 features are scaled simultaneously using the pre-extracted
      SCALE and MIN parameters.
    - This matches the behaviour of the original MinMaxScaler used
      when training the XGBoost models.
    """
    return X * _SCALE + _MIN


def _get_features(ctx):
    """
    Return the scaled features used by the ONNX model, shape (N, 6).
    They do not depend on the IMT, so they are computed only once.

    Parameters
    ----------
    ctx : numpy.recarray
        Must provide fields: mag, rake, rjb, vs30
    """
    N = len(ctx)

    Mw   = np.asarray(ctx.mag,  dtype=float)
    RJB  = np.asarray(ctx.rjb,  dtype=float)
    Vs30 = np.asarray(ctx.vs30, dtype=float)
    rake = np.asarray(ctx.rake, dtype=float)

    # Fault mechanism flags (vectorized)
    normal      = np.zeros(N, dtype=float)
    reverse     = np.zeros(N, dtype=float)
    strike_slip = np.zeros(N, dtype=float)

    normal[rake < -30.0] = 1.0
    reverse[rake > 30.0] = 1.0
    strike_slip[(rake >= -30.0) & (rake <= 30.0)] = 1.0

    # Order: Mw, Vs30, RJB, normal, reverse, strike_slip
    X = np.column_stack([Mw, Vs30, RJB, normal, reverse, strike_slip])
    return _scale_features(X).astype(np.float32)


def _get_key(imt):
    """
    Return the name of the ONNX output for the IMT and its kind
    (PGA, PGV or SA)
    """
    if imt.string == "PGA":
        return "ln(PGA)", "PGA"
    elif imt.string == "PGV":
        return "ln(PGV)", "PGV"
    elif imt.period:
        return f"ln(PSA={float(imt.period)})", "SA"
    try:
        imt_str = str(imt)
    except Exception:
        imt_str = repr(imt)
    raise ValueError(f"IMT {imt_str} not supported in Mohammadi2023Turkiye")


def _predict_ln_im(keys, X_scaled, sess):
    """
    Evaluate the bundled ONNX model once and return the ln(IM) in
    training units, one array for each output name in keys.
    """
    input_name = sess.get_inputs()[0].name  # Should be 'float_input'

    # Run inference only for the requested outputs
    outs = sess.run(keys, {input_name: X_scaled})
    return [np.asarray(out, dtype=float).reshape(-1) for out in outs]


class Mohammadi2023Turkiye(GMPE):
    """
    Machine-learning Ground-Motion Model for Turkiye (Mohammadi et al., 2023).

    Citation
    --------
    Mohammadi A, Karimzadeh S, Banimahd SA, Ozsarac V, Lourenço PB (2023).
    "The potential of region-specific machine-learning-based ground motion models:
    application to Turkiye."
    Soil Dynamics and Earthquake Engineering, 172:108008.
    https://doi.org/10.1016/j.soildyn.2023.108008
    """

    # Tectonic region
    DEFINED_FOR_TECTONIC_REGION_TYPE = const.TRT.ACTIVE_SHALLOW_CRUST

    # Intensity measure types
    DEFINED_FOR_INTENSITY_MEASURE_TYPES = {PGA, PGV, SA}

    # Component: geometric mean or closest available
    DEFINED_FOR_INTENSITY_MEASURE_COMPONENT = const.IMC.GEOMETRIC_MEAN

    # Std dev types – order doesn't matter; mapping is defined in code.
    DEFINED_FOR_STANDARD_DEVIATION_TYPES = {
        const.StdDev.INTRA_EVENT,
        const.StdDev.INTER_EVENT,
        const.StdDev.TOTAL,}

    # Reference velocity (not really used but required by some tools)
    DEFINED_FOR_REFERENCE_VELOCITY = 760.0

    # Required contexts
    REQUIRES_RUPTURE_PARAMETERS = {"mag", "rake"}
    REQUIRES_DISTANCES = {"rjb"}
    REQUIRES_SITES_PARAMETERS = {"vs30"}

    def __init__(self):
        self.sigma_intra = {}
        self.tau_inter = {}
        self.phi_total = {}
        if not os.path.exists(_STDS_FILE):
            raise IOError(f"Cannot find stds.csv at {_STDS_FILE}")

        with open(_STDS_FILE, newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                key = row["ID"]
                self.sigma_intra[key] = float(row["Sigma"])
                self.tau_inter[key]   = float(row["Tau"])
                self.phi_total[key]   = float(row["Phi"])

        model_path = os.path.join(_DATA_DIR, _BUNDLED_MODEL_NAME)
        with gzip.open(model_path, "rb") as f:
            model_bytes = f.read()
        self.session = PicklableInferenceSession(
            model_bytes, type(self).__name__)

    def compute(self, ctx: np.recarray, imts, mean, sig, tau, phi):
        """
        Compute method for Mohammadi et al. 2023 GSIM.
        """
        # features and model run are shared by all the IMTs
        X_scaled = _get_features(ctx)
        outputs = [_get_key(imt) for imt in imts]
        ln_ims = _predict_ln_im([key for key, _ in outputs], X_scaled,
                                self.session)
        for m, ((key, kind), ln_im_t) in enumerate(zip(outputs, ln_ims)):
            if kind in ("PGA", "SA"):
                # cm/s^2 -> g (still in ln)
                ln_im = ln_im_t - np.log(981.0)
            else:
                # PGV already in cm/s
                ln_im = ln_im_t
            # Fill rows for IMT m
            mean[m, :] = ln_im
            # Standard deviations from stds.csv (all in ln-units)
            #   Sigma -> intra-event
            #   Tau   -> inter-event
            #   Phi   -> total
            sig[m, :] = self.phi_total[key]     # TOTAL
            tau[m, :] = self.tau_inter[key]     # INTER-EVENT
            phi[m, :] = self.sigma_intra[key]   # INTRA-EVENT
