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
Module :mod:`openquake.hazardlib.source.complex_fault`
defines :class:`ComplexFaultSource`.
"""
import copy
from functools import lru_cache
import numpy

from scipy.stats import truncnorm
from openquake.hazardlib import mfd
from openquake.hazardlib.codes import COMPLEX_FAULT
from openquake.hazardlib.source.base import ParametricSeismicSource
from openquake.hazardlib.source.simple_fault import num_pieces
from openquake.hazardlib.geo.line import Line
from openquake.hazardlib.geo.point import Point
from openquake.hazardlib.geo.surface.complex_fault import ComplexFaultSurface
from openquake.hazardlib.geo.nodalplane import NodalPlane
from openquake.hazardlib.source.rupture import ParametricProbabilisticRupture

MINWEIGHT = 100


@lru_cache(maxsize=256)
def whole_fault_mesh(edges_key, mesh_spacing, check=False):
    """
    :param edges_key: tuple of edges, each a tuple of (lon, lat, depth)
    :param mesh_spacing: the rupture mesh spacing in km
    :param check: if True, check the projected polygon (in preclassical)
    :returns: the whole-fault mesh and its (cell_length, cell_area) arrays

    Bounded LRU cache: sources sharing the same geometry (the magnitude
    splits of a source and the copies in many logic-tree branches) reuse
    the mesh, which is expensive to build (0.5 s for int_1 in SAM, split
    in 39 magnitudes); the cache is per process, so nothing is added to
    the pickled sources.
    """
    edges = [Line([Point(*p) for p in edge]) for edge in edges_key]
    surface = ComplexFaultSurface.from_fault_data(edges, mesh_spacing)
    if check:
        surface.check_proj_polygon()
    mesh = surface.mesh
    _center, cell_length, _width, cell_area = mesh.get_cell_dimensions()
    return mesh, cell_length, cell_area


def _float_ruptures(rupture_area, rupture_length, cell_area, cell_length):
    """
    Get all possible unique rupture placements on the fault surface.

    :param rupture_area:
        The area of the rupture to float on the fault surface, in squared km.
    :param rupture_length:
        The target length (spatial extension along fault trace) of the rupture,
        in km.
    :param cell_area:
        2d numpy array representing area of mesh cells in squared km.
    :param cell_length:
        2d numpy array of the shape as ``cell_area`` representing cells'
        length in km.
    :returns:
        A list of slice objects. Number of items in the list is equal to number
        of possible locations of the requested rupture on the fault surface.
        Each slice can be used to get a portion of the whole fault surface mesh
        that would represent the location of the rupture.
    """
    nrows, ncols = cell_length.shape

    if rupture_area >= numpy.sum(cell_area):
        # requested rupture area exceeds the total surface area.
        # return the single slice that doesn't cut anything out.
        return [slice(None)]

    rupture_slices = []

    dead_ends = set()
    for row in range(nrows):
        for col in range(ncols):
            if col in dead_ends:
                continue
            # find the lengths of all possible subsurfaces containing
            # only the current row and from the current column till
            # the last one.
            lengths_acc = numpy.add.accumulate(cell_length[row, col:])
            # find the "best match" number of columns, the one that gives
            # the least difference between actual and requested rupture
            # length (note that we only consider top row here, mainly
            # for simplicity: it's not yet clear how many rows will we
            # end up with).
            rup_cols = numpy.argmin(numpy.abs(lengths_acc - rupture_length))
            last_col = rup_cols + col + 1
            if last_col == ncols and lengths_acc[rup_cols] < rupture_length:
                # rupture doesn't fit along length (the requested rupture
                # length is greater than the length of the part of current
                # row that starts from the current column).
                if col != 0:
                    # if we are not in the first column, it means that we
                    # hit the right border, so we need to go to the next
                    # row.
                    break

            # now try to find the optimum (the one providing the closest
            # to requested area) number of rows.
            areas_acc = numpy.sum(cell_area[row:, col:last_col], axis=1)
            areas_acc = numpy.add.accumulate(areas_acc, axis=0)
            rup_rows = numpy.argmin(numpy.abs(areas_acc - rupture_area))
            last_row = rup_rows + row + 1
            if last_row == nrows and areas_acc[rup_rows] < rupture_area:
                # rupture doesn't fit along width.
                # we can try to extend it along length but only if we are
                # at the first row
                if row == 0:
                    if last_col == ncols:
                        # there is no place to extend, exiting
                        return rupture_slices
                    else:
                        # try to extend along length
                        areas_acc = numpy.sum(cell_area[:, col:], axis=0)
                        areas_acc = numpy.add.accumulate(areas_acc, axis=0)
                        rup_cols = numpy.argmin(
                            numpy.abs(areas_acc - rupture_area))
                        last_col = rup_cols + col + 1
                        if last_col == ncols \
                                and areas_acc[rup_cols] < rupture_area:
                            # still doesn't fit, return
                            return rupture_slices
                else:
                    # row is not the first and the required area exceeds
                    # available area starting from target row and column.
                    # mark the column as "dead end" so we don't create
                    # one more rupture from the same column on all
                    # subsequent rows.
                    dead_ends.add(col)

            # here we add 1 to last row and column numbers because we want
            # to return slices for cutting the mesh of vertices, not the cell
            # data (like cell_area or cell_length).
            rupture_slices.append((slice(row, last_row + 1),
                                   slice(col, last_col + 1)))
    return rupture_slices


class ComplexFaultSource(ParametricSeismicSource):
    """
    Complex fault source typology represents seismicity occurring on a fault
    surface with an arbitrarily complex geometry.

    :param edges:
        A list of :class:`~openquake.hazardlib.geo.line.Line` objects,
        representing fault source geometry. See
        :meth:`openquake.hazardlib.geo.surface.complex_fault.ComplexFaultSurface.from_fault_data`.
    :param rake:
        Angle describing rupture propagation direction in decimal degrees.

    See also :class:`openquake.hazardlib.source.base.ParametricSeismicSource`
    for description of other parameters.

    :raises ValueError:
        If :meth:`~openquake.hazardlib.geo.surface.complex_fault.
        ComplexFaultSurface.check_fault_data` fails or if rake value is
        invalid.
    """
    code = COMPLEX_FAULT
    # a slice of the rupture_slices, thus splitting the source
    pos_slice = slice(None)
    MODIFICATIONS = {
        'adjust_aspect_ratio',
        'adjust_mfd_from_slip',
        'set_aspect_ratio',
        'set_geometry',
        'set_msr',
    }

    def __init__(self, source_id, name, tectonic_region_type, mfd,
                 rupture_mesh_spacing, magnitude_scaling_relationship,
                 rupture_aspect_ratio, temporal_occurrence_model,
                 # complex fault specific parameters
                 edges, rake):
        super().__init__(
            source_id, name, tectonic_region_type, mfd, rupture_mesh_spacing,
            magnitude_scaling_relationship, rupture_aspect_ratio,
            temporal_occurrence_model)
        NodalPlane.check_rake(rake)
        ComplexFaultSurface.check_fault_data(edges, rupture_mesh_spacing)
        self.edges = edges
        self.rake = rake

    def get_fault_surface_area(self):
        """
        Computes the area covered by the surface of the fault.

        :returns:
            A float defining the area of the surface of the fault [km^2]
        """
        # The mesh spacing is hardcoded to guarantee stability in the values
        # computed
        sfc = ComplexFaultSurface.from_fault_data(self.edges, 2.0)
        return sfc.get_area()

    def iter_ruptures(self, **kwargs):
        """
        See :meth:
        `openquake.hazardlib.source.base.BaseSeismicSource.iter_ruptures`.

        Uses :func:`_float_ruptures` for finding possible rupture locations
        on the whole fault surface. It accepts some configuration parameters
        such as a `step` parameter that controls the execution of additional
        checks and the `count` flag, when True the function
        """
        step = kwargs.get('step', 1)
        only_rates = kwargs.get('rates', False)
        eps_ar_low = kwargs.get('eps_low', None)
        eps_ar_upp = kwargs.get('eps_upp', None)
        num_bins = kwargs.get('num_bins', None)

        edges_key = tuple(
            tuple((p.longitude, p.latitude, p.depth) for p in edge.points)
            for edge in self.edges)
        # do the expensive check of the polygon only in preclassical
        wf_mesh, cell_length, cell_area = whole_fault_mesh(
            edges_key, self.rupture_mesh_spacing, step > 1)

        # Get the magnitude scaling relationship
        msr = self.magnitude_scaling_relationship

        # Loop over the range of magnitudes admitted
        for mag, mag_occ_rate in self.get_annual_occurrence_rates():
            rates = []

            # Computing rupture parameters
            rupture_area = msr.get_median_area(mag, self.rake)

            # Create the list with the values of the rupture length
            if eps_ar_upp is not None and eps_ar_low is not None:
                rup_lens, pmf = _get_lengths(
                    msr, mag, eps_ar_low, eps_ar_upp, num_bins, rupture_area)
            else:
                rup_lens = [numpy.sqrt(
                    rupture_area * self.get_aspect_ratio(mag))]
                pmf = [1.0]

            # Internal check on the MFD
            assert numpy.abs(1.0 - numpy.sum(pmf)) < 1e-5

            # Loop over the rupture lengths
            for rupture_length, wei in zip(rup_lens, pmf):

                # Generate rupture slices
                rupture_slices = _float_ruptures(
                    rupture_area, rupture_length, cell_area, cell_length)

                # Compute occurrence rate for each rupture
                occurrence_rate = mag_occ_rate / len(rupture_slices) * wei

                # the slices cover a 2D grid of positions (along strike and
                # dip), so the subsampling is quadratic in the step, as for
                # the simple faults; this matters in preclassical, see
                # source_weight.estimate_weight
                sampled = rupture_slices[self.pos_slice][::step ** 2]
                if only_rates:
                    rates.extend([occurrence_rate] * len(sampled))
                    continue

                for rupture_slice in sampled:
                    # Create the surface of the rupture
                    mesh = wf_mesh[rupture_slice]
                    surface = ComplexFaultSurface(mesh)

                    # XXX: use surface centroid as rupture's hypocenter
                    # XXX: instead of point with middle index
                    hypocenter = mesh.get_middle_point()

                    # Create the rupture
                    rup = ParametricProbabilisticRupture(
                        mag, self.rake, self.tectonic_region_type,
                        hypocenter, surface, occurrence_rate,
                        self.temporal_occurrence_model)
                    rup.mag_occ_rate = mag_occ_rate
                    # the first column of the rupture in the fault mesh,
                    # i.e. its position along strike
                    rup.strike_column = (rupture_slice[1].start or 0
                                         if isinstance(rupture_slice, tuple)
                                         else 0)
                    yield rup

            if only_rates:
                yield numpy.array(rates)

    def count_ruptures(self):
        """
        See :meth:
        `openquake.hazardlib.source.base.BaseSeismicSource.count_ruptures`.
        """
        if not hasattr(self, '_nr'):
            self._nr = [len(r) for r in self.iter_ruptures(rates=True)]
            self._num_ruptures = sum(self._nr)
        return self._num_ruptures

    def modify_set_geometry(self, edges, spacing):
        """
        Modifies the complex fault geometry
        """
        ComplexFaultSurface.check_fault_data(edges, spacing)
        self.edges = edges
        self.rupture_mesh_spacing = spacing

    def __iter__(self):
        mag_rates = self.get_annual_occurrence_rates()
        if len(mag_rates) == 1:  # not splittable
            yield self
            return
        self.count_ruptures()
        for i, (mag, rate) in enumerate(mag_rates):
            # a magnitude with many (or big) ruptures is split in n sources,
            # each with one rupture position every n, as for the multifault
            # sources; the occurrence rates are the ones of the magnitude
            n = min(num_pieces(self, mag, self._nr[i]), self._nr[i])
            for j in range(n):
                src = copy.copy(self)
                src.mfd = mfd.ArbitraryMFD([mag], [rate])
                src.source_id = '%s:%d' % (self.source_id, i)
                if n == 1:
                    src._num_ruptures = self._nr[i]
                    yield src
                    continue
                src.pos_slice = slice(j, None, n)
                del src._nr  # recomputed with pos_slice
                src._num_ruptures = 0
                if src.num_ruptures:
                    yield src

    @property
    def polygon(self):
        """
        The underlying polygon
        `"""
        return ComplexFaultSurface.surface_projection_from_fault_data(
            self.edges)

    def wkt(self):
        """
        :returns: the geometry as a WKT string
        """
        return self.polygon.wkt


def _get_lengths(msr, mag, eps_ar_low, eps_ar_upp, num_bins, rupture_area):
    """
    Computes rupture lengths and the corresponding PMF using a magnitude
    scaling relationship median value and the associated uncertainty
    """

    log10_ar_std = ((msr.get_std_dev_length(mag)**2 +
                     msr.get_std_dev_width(mag)**2))**0.5

    # Mean aspect ratio
    mean_log_asr = numpy.log10(msr.get_median_length(mag) /
                               msr.get_median_width(mag))

    # Shape parameters of the double truncated Gaussian
    shp_a = ((mean_log_asr + eps_ar_low * log10_ar_std) / log10_ar_std)
    shp_b = ((mean_log_asr + eps_ar_upp * log10_ar_std) / log10_ar_std)

    # Normalized x-values
    asr_norm = numpy.linspace(shp_a, shp_b, num_bins + 1)

    # Compute mid point of each bin
    mid = asr_norm[:-1] + numpy.diff(asr_norm) / 2

    # Compute the pdf for the mid of each bin
    pmf = truncnorm.pdf(mid, shp_a, shp_b)
    pmf /= numpy.sum(pmf)

    # Get aspect ratios
    asrs = 10.0**((mid * log10_ar_std) + mean_log_asr)

    # Compute rupture lenghts
    rup_lens = numpy.sqrt(rupture_area * asrs)

    return rup_lens, pmf
