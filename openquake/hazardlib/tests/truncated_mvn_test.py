# The Hazard Library
# Copyright (C) 2026 GEM Foundation
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program. If not, see <http://www.gnu.org/licenses/>.

import numpy

from openquake.hazardlib.truncated_mvn import TruncatedMVN


def test_shifted_mean():
    cov = numpy.array([[2., .2, .5], [.2, 1., .1], [.5, .1, 3.]])
    mean = numpy.array([1., -2., 3.])
    lb = numpy.array([-2., -3., -2.])
    ub = numpy.array([2., 3., 2.])
    zero = TruncatedMVN(numpy.zeros(3), cov.copy(), lb.copy(), ub.copy(), 42)
    shifted = TruncatedMVN(mean, cov.copy(), lb + mean, ub + mean, 42)
    for n in (1, 17, 101):
        expected = zero.sample(n) + mean[:, None]
        actual = shifted.sample(n)
        numpy.testing.assert_allclose(actual, expected, rtol=0, atol=1e-12)
        assert numpy.all(actual >= (lb + mean)[:, None])
        assert numpy.all(actual <= (ub + mean)[:, None])
