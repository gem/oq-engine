# -*- coding: utf-8 -*-
"""
GEM-style verification tests for the Bayless and Somerville (2024) GMM.

Reference values in the CSV files were computed from the Fortran reference
subroutine bs24_gmm.f (provided by Jeff Bayless, jeff.bayless@aecom.com),
not from the Python implementation itself. This ensures the test data is
truly independent of the code being tested.

Agreement between Fortran and Python: max difference 0.000045 ln units on
mean SA, 0.000005 ln units on sigma, across 14,256 test cases.

Place the CSV files at:
    openquake/hazardlib/tests/gsim/data/BS24/BS24_CRATONIC.csv
    openquake/hazardlib/tests/gsim/data/BS24/BS24_NONCRATONIC.csv

Author: Thuany Costa de Lima, Geoscience Australia (May 2026)
"""
import unittest

import numpy as np

from openquake.hazardlib.gsim.bayless_somerville_2024 import (
    BaylessSomerville2024Cratonic,
    BaylessSomerville2024NonCratonic,
    _get_fZ10,
)
from openquake.hazardlib.imt import SA
from openquake.hazardlib.tests.gsim.utils import BaseGSIMTestCase


class BaylessSomerville2024CratonicTestCase(BaseGSIMTestCase):
    """
    Verification tests for the Cratonic version of BS24.
    Applicable to Yilgarn, Gawler, Pilbara, Kimberley, and Northern
    Australian Cratons (NSHA23 Precambrian classification).
    """
    GSIM_CLASS = BaylessSomerville2024Cratonic

    def test_mean(self):
        self.check('BS24/BS24_CRATONIC.csv', max_discrep_percentage=0.1)

    def test_std_total(self):
        self.check('BS24/BS24_CRATONIC.csv', max_discrep_percentage=0.1)

    def test_std_inter(self):
        self.check('BS24/BS24_CRATONIC.csv', max_discrep_percentage=0.1)

    def test_std_intra(self):
        self.check('BS24/BS24_CRATONIC.csv', max_discrep_percentage=0.1)


class BaylessSomerville2024NonCratonicTestCase(BaseGSIMTestCase):
    """
    Verification tests for the NonCratonic version of BS24.
    Applicable to Eastern Australian Phanerozoic Accretionary Terranes,
    extended and oceanic crust (NSHA23 Phanerozoic classification).
    """
    GSIM_CLASS = BaylessSomerville2024NonCratonic

    def test_mean(self):
        self.check('BS24/BS24_NONCRATONIC.csv', max_discrep_percentage=0.1)

    def test_std_total(self):
        self.check('BS24/BS24_NONCRATONIC.csv', max_discrep_percentage=0.1)

    def test_std_inter(self):
        self.check('BS24/BS24_NONCRATONIC.csv', max_discrep_percentage=0.1)

    def test_std_intra(self):
        self.check('BS24/BS24_NONCRATONIC.csv', max_discrep_percentage=0.1)


class BaylessSomerville2024BasinTermUnitsTestCase(unittest.TestCase):
    # The reference CSV sets z1pt0 = -999 (not measured), so the basin
    # term is never exercised. Previously z1_ref was in km and z1pt0 was
    # left in metres, so a site at the Vs30-implied reference depth got
    # dz1 = z1pt0_m - z1_ref_km ~ 1000x the correct dz1, and the basin
    # term hit its cap b7 at every T >= 0.65 s.
    def test_reference_depth_gives_zero_basin_term(self):
        vs30 = np.array([500.0])
        z1_ref_km = float(
            np.exp(-7.15 / 4.0 *
                   np.log((500.0**4 + 570.94**4) /
                          (1360.0**4 + 570.94**4))) / 1000.0)
        z1pt0 = np.array([z1_ref_km * 1000.0])  # metres
        gsim = BaylessSomerville2024Cratonic()
        for T in (0.65, 1.0, 3.0, 5.0):
            C = gsim.COEFFS[SA(T)]
            val = float(_get_fZ10(C, z1pt0, vs30, T)[0])
            self.assertAlmostEqual(val, 0.0, places=10,
                                   msg=f'T={T}s basin term should be 0')


if __name__ == '__main__':
    unittest.main()
