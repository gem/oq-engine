# -*- coding: utf-8 -*-
# vim: tabstop=4 shiftwidth=4 softtabstop=4
#
# Copyright (C) 2024-2025, GEM Foundation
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

import io
import base64
import numpy
import functools
import math
from pathlib import Path
from shapely.geometry import Polygon, box
from dataclasses import dataclass
from typing import Any
from openquake.commonlib import readinput, datastore
from openquake.hazardlib.geo.utils import PolygonPatch


def auto_limits(ax):
    # Set the plot to display all contents and return the limits determined
    # automatically
    ax.set_xlim(auto=True)
    ax.set_ylim(auto=True)
    ax.relim()
    ax.autoscale_view()
    xlim = ax.get_xlim()
    ylim = ax.get_ylim()
    return xlim, ylim


def adjust_limits(ax, xlim, ylim, padding=1):
    # Add some padding around the limits and give a square aspect to the plot
    x_min, x_max = xlim
    y_min, y_max = ylim
    x_min, x_max = x_min - padding, x_max + padding
    y_min, y_max = y_min - padding, y_max + padding
    x_range = x_max - x_min
    y_range = y_max - y_min
    max_range = max(x_range, y_range)
    x_center = (x_min + x_max) / 2
    y_center = (y_min + y_max) / 2
    xlim = x_center - max_range / 2, x_center + max_range / 2
    ylim = y_center - max_range / 2, y_center + max_range / 2
    ax.set_xlim(*xlim)
    ax.set_ylim(*ylim)


def _polygon_to_path(polygon):
    # Private: convert a shapely polygon (with holes) into a matplotlib Path
    from matplotlib.path import Path as MplPath
    if polygon.is_empty:
        return None
    vertices = []
    codes = []
    # Exterior
    ext_coords = numpy.array(polygon.exterior.coords)
    vertices.append(ext_coords)
    codes.append(
        [MplPath.MOVETO] + [MplPath.LINETO] * (len(ext_coords) - 2)
        + [MplPath.CLOSEPOLY])
    # Interiors, holes
    for interior in polygon.interiors:
        int_coords = numpy.array(interior.coords)
        vertices.append(int_coords)
        codes.append(
            [MplPath.MOVETO] + [MplPath.LINETO] * (len(int_coords) - 2)
            + [MplPath.CLOSEPOLY])
    return MplPath(numpy.concatenate(vertices), numpy.concatenate(codes))


def add_borders(
        ax, read_df=readinput.read_countries_df,
        facecolor='#F5F5F2',   # Very light grey
        edgecolor='#D0D0D0',   # Faint grey for borders
        linewidth=0.4, alpha=1.0, zorder=0,
        sea_color='#E0F2F7'):  # Pale blue
    """
    Draw filled land regions clipped to the current viewport,
    with seas colored via the axes background.
    Automatically updates on zoom/pan.
    """

    from matplotlib.patches import PathPatch
    from matplotlib.collections import PatchCollection

    df = read_df()
    geometries = df.geometry.values
    sindex = df.sindex
    ax.set_facecolor(sea_color)

    # Persistent storage for the collection
    state = {'coll': None, 'busy': False}

    def redraw(event_ax=None):
        # matplotlib >= 3.11 emits xlim_changed from get_xlim(), so
        # _redraw can re-enter redraw: skip the nested calls
        if state['busy']:
            return
        state['busy'] = True
        try:
            _redraw()
        finally:
            state['busy'] = False

    def _redraw():
        # Private: called only through redraw, which guards it
        if state['coll'] is not None:
            state['coll'].remove()
            state['coll'] = None

        # Get current viewport
        xmin, xmax = ax.get_xlim()
        ymin, ymax = ax.get_ylim()
        viewport = box(xmin, ymin, xmax, ymax)
        # Spatial query to only process what is visible
        idx = list(sindex.intersection((xmin, ymin, xmax, ymax)))
        patches = []

        for geom in geometries[idx]:
            try:
                clipped = geom.intersection(viewport)
                if clipped.is_empty:
                    continue
                parts = (clipped.geoms if hasattr(clipped, 'geoms')
                         else [clipped])
                for part in parts:
                    if isinstance(part, Polygon):
                        path = _polygon_to_path(part)
                        if path:
                            patches.append(PathPatch(path))
            except Exception:
                continue

        if patches:
            pc = PatchCollection(
                patches, facecolor=facecolor, edgecolor=edgecolor,
                linewidth=linewidth, alpha=alpha, zorder=zorder)
            # the borders are clipped to the viewport and must not take
            # part in the autoscaling: with matplotlib >= 3.11 autolim=True
            # requests an autoscale, so redraw from xlim_changed during
            # autoscale_view makes the view limits stale again, causing an
            # infinite recursion with interactive backends (e.g. macosx)
            ax.add_collection(pc, autolim=False)
            state['coll'] = pc

        # Draw without full GUI refresh for speed
        ax.figure.canvas.draw_idle()

    # Re-calculate borders only when the user stops zooming/panning
    ax.callbacks.connect('xlim_changed', redraw)
    ax.callbacks.connect('ylim_changed', redraw)
    # Initial draw
    redraw()


def viewport_label_point(geom, viewport):
    """
    Return a label point guaranteed to be inside
    the visible portion of the geometry.
    """
    try:
        rp = geom.representative_point()
        if viewport.contains(rp):
            return rp
        clipped = geom.intersection(viewport)
        if clipped.is_empty:
            return None
        return clipped.representative_point()
    except Exception:
        return None


def add_region_labels(
        ax, read_df=readinput.read_countries_df, label_field='code',
        fontsize=8, max_extent_deg=40):
    """
    Add region labels that update dynamically on zoom/pan.

    :param ax: matplotlib axis
    :param read_df: function returning DataFrame with 'geom' column
    :param label_field: column name used for labeling
    :param fontsize: label font size
    :param max_extent_deg: hide labels if view wider than this (degrees)
    """

    df = read_df()
    geometries = df.geometry.values
    labels = df[label_field].values
    sindex = df.sindex

    state = {'texts': []}

    def redraw(event_ax):
        # Remove old labels
        for txt in state['texts']:
            txt.remove()
        state['texts'].clear()
        xmin, xmax = event_ax.get_xlim()
        ymin, ymax = event_ax.get_ylim()
        # Hide labels when zoomed too far out
        if (xmax - xmin) > max_extent_deg:
            event_ax.figure.canvas.draw_idle()
            return
        viewport = box(xmin, ymin, xmax, ymax)
        # spatial index query
        idx = list(sindex.intersection((xmin, ymin, xmax, ymax)))
        for i in idx:
            geom = geometries[i]
            if not geom.intersects(viewport):
                continue
            pt = viewport_label_point(geom, viewport)
            if pt is None:
                continue
            txt = event_ax.text(
                pt.x, pt.y, str(labels[i]), ha='center', va='center',
                fontsize=fontsize, color='0.25', zorder=10)
            state['texts'].append(txt)
        event_ax.figure.canvas.draw_idle()

    # Initial draw
    redraw(ax)
    # Redraw on viewport change
    ax.callbacks.connect('xlim_changed', redraw)
    ax.callbacks.connect('ylim_changed', redraw)


def add_cities(ax, xlim, ylim, read_df=readinput.read_cities_df,
               lon_field='longitude', lat_field='latitude',
               label_field='name'):
    data = read_df(lon_field, lat_field, label_field)
    if data is None:
        return
    data = data[(data[lon_field] >= xlim[0]) & (data[lon_field] <= xlim[1])
                & (data[lat_field] >= ylim[0]) & (data[lat_field] <= ylim[1])]
    if len(data) == 0:
        return
    ax.scatter(data[lon_field], data[lat_field], label="Populated places",
               s=2, color='black', alpha=0.5)
    for _, row in data.iterrows():
        ax.text(row[lon_field], row[lat_field], row[label_field], fontsize=7,
                ha='right', alpha=0.5)


def get_country_iso_codes(calc_id, assetcol):
    dstore = datastore.read(calc_id)
    try:
        ALL_ID_0 = dstore['assetcol/tagcol/ID_0'][:]
        ID_0 = ALL_ID_0[numpy.unique(assetcol['ID_0'])]
    except KeyError:  # ID_0 might be missing
        id_0_str = None
    else:
        id_0_str = ', '.join(id_0.decode('utf8') for id_0 in ID_0)
    return id_0_str


def plt_to_base64(plt):
    """
    The base64 string can be passed to a Django template and embedded
    directly in HTML, without having to save the image to disk
    """
    bio = io.BytesIO()
    plt.savefig(bio, format='png', bbox_inches='tight')
    bio.seek(0)
    img_base64 = base64.b64encode(bio.getvalue()).decode('utf-8')
    return img_base64


def plot_shakemap(shakemap_array, imt, backend=None, figsize=(10, 10),
                  with_cities=False, return_base64=False,
                  rupture=None, data_alpha=0.8):
    import matplotlib.pyplot as plt
    if backend is not None:
        # we may need to use a non-interactive backend
        import matplotlib
        matplotlib.use(backend)

    # Constrained layout prevents labels from being cut off
    fig, ax = plt.subplots(figsize=figsize, layout='constrained')
    lons = shakemap_array['lon']
    lats = shakemap_array['lat']
    gmf = shakemap_array['val'][imt]

    # Force the axes to shrink to the map's shape instead of staying square
    ax.set_adjustable('box')

    # Calculate data extent and add padding
    lon_min, lon_max = numpy.min(lons), numpy.max(lons)
    lat_min, lat_max = numpy.min(lats), numpy.max(lats)
    # Add 10% padding around the data
    lon_pad = (lon_max - lon_min) * 0.1
    lat_pad = (lat_max - lat_min) * 0.1

    view_limits = [
        lon_min - lon_pad, lon_max + lon_pad,
        lat_min - lat_pad, lat_max + lat_pad
    ]

    # Draw basemap
    # add_borders uses ax.get_xlim/ylim, so we set them now
    ax.set_xlim(view_limits[0], view_limits[1])
    ax.set_ylim(view_limits[2], view_limits[3])
    add_borders(ax, alpha=1.0, zorder=0)

    marker_size = 5
    coll = ax.scatter(shakemap_array['lon'], shakemap_array['lat'], c=gmf,
                      cmap='jet', s=marker_size)

    fig.colorbar(coll, ax=ax, shrink=0.6)

    if rupture is not None:
        add_rupture(ax, rupture, hypo_alpha=0.8, hypo_markersize=8,
                    surf_alpha=0.9, surf_facecolor='none',
                    surf_linestyle='-', zorder=4)

    ax.set_xlabel('Longitude')
    ax.set_ylabel('Latitude')
    ax.set_title(f'Avg GMF for {imt}')

    if with_cities:
        # Pass the padded limits to add_cities
        add_cities(ax, (view_limits[0], view_limits[1]),
                   (view_limits[2], view_limits[3]))

    if return_base64:
        return plt_to_base64(plt)
    return plt


def plot_avg_gmf(ex, imt):
    import matplotlib.pyplot as plt
    _fig, ax = plt.subplots(figsize=(10, 10))
    ax.set_aspect('equal')
    ax.grid(True)
    ax.set_xlabel('Lon')
    ax.set_ylabel('Lat')

    title = 'Avg GMF for %s' % imt
    assetcol = get_assetcol(ex.calc_id)
    if assetcol is not None:
        country_iso_codes = get_country_iso_codes(ex.calc_id, assetcol)
        if country_iso_codes is not None:
            title += ' (Countries: %s)' % country_iso_codes
    ax.set_title(title)

    avg_gmf = ex.get('avg_gmf?imt=%s' % imt)
    gmf = avg_gmf[imt]
    markersize = 5
    coll = ax.scatter(avg_gmf['lon'], avg_gmf['lat'], c=gmf, cmap='jet',
                      s=markersize)
    plt.colorbar(coll)

    xlim, ylim = auto_limits(ax)
    add_borders(ax)
    adjust_limits(ax, xlim, ylim)
    return plt


def add_surface(ax, surface, label, alpha=0.5, facecolor=None, linestyle='-',
                zorder=4):
    fill_params = {
        'alpha': alpha,
        'edgecolor': 'grey',
        'linewidth': 1.2,
        'linestyle': linestyle,
        'label': label,
        'zorder': zorder,
    }
    if facecolor is not None:
        fill_params['facecolor'] = facecolor
    ax.fill(*surface.get_surface_boundaries(), **fill_params)


def add_rupture(ax, rup, hypo_alpha=0.5, hypo_markersize=8, surf_alpha=0.5,
                surf_facecolor=None, surf_linestyle='-', zorder=5):
    """
    Plots the rupture surface and hypocenter.
    """
    from matplotlib import patheffects

    # Plot the Surface Traces/Projections
    if hasattr(rup.surface, 'surfaces'):
        for surf_idx, surface in enumerate(rup.surface.surfaces):
            add_surface(ax, surface, label=f'Surface {surf_idx}',
                        alpha=surf_alpha, facecolor=surf_facecolor,
                        linestyle=surf_linestyle, zorder=zorder)
    else:
        add_surface(ax, rup.surface, label='Surface',
                    alpha=surf_alpha, facecolor=surf_facecolor,
                    linestyle=surf_linestyle, zorder=zorder)

    # Plot the Hypocenter
    # Using a white outline (path_effects) ensures the orange star is visible
    # against both light sea and dark intensity colors.
    ax.plot(rup.hypocenter.x, rup.hypocenter.y,
            marker='*', color='#FFD700',  # Bright Gold/Orange
            markeredgecolor='black', markeredgewidth=0.7,
            label='Hypocenter', alpha=hypo_alpha,
            linestyle='', markersize=hypo_markersize,
            zorder=zorder + 1,
            path_effects=[patheffects.withStroke(
                linewidth=2, foreground="white")])


def plot_rupture(rup, backend=None, figsize=(10, 10),
                 with_cities=False, with_borders=True,
                 with_region_labels=False, return_base64=False):
    # NB: matplotlib is imported inside since it is a costly import
    import matplotlib.pyplot as plt
    if backend is not None:
        # we may need to use a non-interactive backend
        import matplotlib
        matplotlib.use(backend)
    _fig, ax = plt.subplots(figsize=figsize)
    title = f"width={rup.surface.get_width():.4f}"
    if hasattr(rup.surface, 'length'):
        title += f", length={rup.surface.length:.4f}"
    title += f", area={rup.surface.get_area():.4f}"
    ax.set_title(title)
    ax.set_aspect('equal')
    ax.grid(True)
    add_rupture(ax, rup)
    xlim, ylim = auto_limits(ax)
    if with_borders:
        add_borders(ax)
    if with_region_labels:
        add_region_labels(ax)
    if with_cities:
        add_cities(ax, xlim, ylim)
    adjust_limits(ax, xlim, ylim, padding=3)
    ax.legend()
    if return_base64:
        return plt_to_base64(plt)
    else:
        return plt


def add_surface_3d(ax, surface, label):
    lon, lat, depth = surface.get_surface_boundaries_3d()
    lon_grid = numpy.array([[lon[0], lon[1]], [lon[3], lon[2]]])
    lat_grid = numpy.array([[lat[0], lat[1]], [lat[3], lat[2]]])
    depth_grid = numpy.array([[depth[0], depth[1]], [depth[3], depth[2]]])
    ax.plot_surface(lon_grid, lat_grid, depth_grid, alpha=0.5, label=label)


def plot_rupture_3d(rup):
    # NB: matplotlib is imported inside since it is a costly import
    import matplotlib.pyplot as plt
    fig = plt.figure()
    ax = fig.add_subplot(111, projection='3d')
    if hasattr(rup.surface, 'surfaces'):
        for surf_idx, surface in enumerate(rup.surface.surfaces):
            add_surface_3d(ax, surface, 'Surface %d' % surf_idx)
    else:
        add_surface_3d(ax, rup.surface, 'Surface')
    ax.plot(rup.hypocenter.x, rup.hypocenter.y, rup.hypocenter.z, marker='*',
            color='orange', label='Hypocenter', alpha=.5,
            linestyle='', markersize=8)
    ax.invert_zaxis()  # positive depth goes downwards
    ax.set_xlabel('Longitude')
    ax.set_ylabel('Latitude')
    ax.set_zlabel('Depth')
    ax.legend()
    plt.show()
    return plt


# useful for plotting mmi_tags
def plot_geom(multipol, lons, lats):
    import matplotlib.pyplot as plt
    ax = plt.figure().add_subplot(111)
    for pol in list(multipol.geoms):
        ax.add_patch(PolygonPatch(pol, alpha=0.1))
    plt.scatter(lons, lats, marker='.', color='green')
    plt.show()


def get_assetcol(calc_id):
    try:
        dstore = datastore.read(calc_id)
    except OSError:
        return
    if 'assetcol' in dstore:
        try:
            assetcol = dstore['assetcol'][()]
        except AttributeError:
            assetcol = dstore['assetcol'].array
        return assetcol


def _resolve_limits(ax, x_limits, y_limits, points=None, buffer_ratio=0.05):
    """
    Resolve axis limits ensuring the visibility of the given points
    (i.e. the epicenter or the rupture boundaries) with a margin.
    :param points: a pair (lons, lats) of arrays or None
    :param buffer_ratio: fraction of axis span to use as padding
    """
    # Start from user limits or current limits
    xmin, xmax = x_limits if x_limits else ax.get_xlim()
    ymin, ymax = y_limits if y_limits else ax.get_ylim()

    if points is not None:
        lons, lats = points

        xmin = min(xmin, numpy.min(lons))
        xmax = max(xmax, numpy.max(lons))
        ymin = min(ymin, numpy.min(lats))
        ymax = max(ymax, numpy.max(lats))

        # Calculate current directional spans
        xspan = max(xmax - xmin, 1e-6)
        yspan = max(ymax - ymin, 1e-6)

        # Force the spans to be identical to guarantee a square data viewport
        if xspan > yspan:
            center_y = (ymin + ymax) / 2
            ymin = center_y - (xspan / 2)
            ymax = center_y + (xspan / 2)
            yspan = xspan
        elif yspan > xspan:
            center_x = (xmin + xmax) / 2
            xmin = center_x - (yspan / 2)
            xmax = center_x + (yspan / 2)
            xspan = yspan

        # Apply buffer
        xpad = xspan * buffer_ratio
        ypad = yspan * buffer_ratio

        xmin -= xpad
        xmax += xpad
        ymin -= ypad
        ymax += ypad

    ax.set_xlim(xmin, xmax)
    ax.set_ylim(ymin, ymax)


def _prepare_classified_data(df, admin_boundaries, column, classifier, colors):
    """
    Validates CRS and color counts, then applies classification mapping.
    """
    if len(colors) > classifier.k:
        colors = colors[:classifier.k]
    elif len(colors) < classifier.k:
        raise ValueError(
            f"Not enough colors: got {len(colors)}, need {classifier.k}. "
            f"Please supply at least as many colors as classifier bins."
        )
    if df.crs != admin_boundaries.crs:
        raise ValueError("df and admin_boundaries CRS do not match")
    df = df.copy()
    df["class"] = classifier(df[column])
    return df, colors


def _build_legend_labels(classifier, legend_digits):
    """
    Generates the range strings for the map classification legend.
    """
    bins = numpy.round(classifier.bins, legend_digits)
    labels = [f"≤ {bins[0]:.{legend_digits}f}"]
    labels += [
        f"{bins[i-1]:.{legend_digits}f} – {bins[i]:.{legend_digits}f}"
        for i in range(1, len(bins))
    ]
    labels[-1] = f"> {bins[-2]:.{legend_digits}f}"
    if len(labels) != classifier.k:
        raise RuntimeError("Generated labels do not match number of classes")
    return labels


@functools.lru_cache(maxsize=1)
def _read_basemap(basemap_path, bounds):
    # Cache the visible pixels for successive maps with the same viewport.
    # The georeferenced raster can cover the whole world or just the area
    # being plotted. As before, its transform is assumed to be north-up.
    import rasterio
    xmin, ymin, xmax, ymax = bounds
    with rasterio.open(basemap_path) as src:
        # Round outwards to include partially visible pixels at the edges.
        inverse = ~src.transform
        x0, y0 = inverse * (xmin, ymax)
        x1, y1 = inverse * (xmax, ymin)
        col0 = max(0, math.floor(min(x0, x1)))
        col1 = min(src.width, math.ceil(max(x0, x1)))
        row0 = max(0, math.floor(min(y0, y1)))
        row1 = min(src.height, math.ceil(max(y0, y1)))
        if col1 <= col0 or row1 <= row0:
            return None, None, src.crs
        window = ((row0, row1), (col0, col1))
        crop = src.read(window=window)
        west, south, east, north = src.window_bounds(window)
        image = crop[0] if len(crop) == 1 else numpy.moveaxis(crop, 0, -1)
        return image, (west, east, south, north), src.crs


def _overlay_basemap(ax, basemap_path, target_crs, margin_ratio=0.1):
    # Call after setting the limits so each draw resamples only the
    # viewport and its margin.
    if basemap_path is None:
        # Some plot callers do not use a raster basemap. Impact reports
        # configure one before calling this function.
        return
    # Resolve symlinks and relative segments for the cache key.
    path_str = str(Path(basemap_path).resolve())
    xlim, ylim = ax.get_xlim(), ax.get_ylim()
    xpad = (max(xlim) - min(xlim)) * margin_ratio
    ypad = (max(ylim) - min(ylim)) * margin_ratio
    image, extent, crs = _read_basemap(path_str, (
        min(xlim) - xpad, min(ylim) - ypad,
        max(xlim) + xpad, max(ylim) + ypad))
    if crs != target_crs:
        raise ValueError("Raster CRS does not match vector CRS")
    if image is None:  # the viewport is outside of the raster
        return
    # zorder=0 keeps the basemap below the other layers, even if it is
    # added after them
    ax.imshow(image, extent=extent, alpha=0.8, zorder=0)
    # make sure that adding the image does not change the viewport
    ax.set_xlim(xlim)
    ax.set_ylim(ylim)


def _overlay_cities(ax, cities, city_font_size):
    """
    Plots city markers and dynamically adjusts text placements to prevent
    collisions.
    """
    if not cities:
        return
    import matplotlib.patheffects as path_effects
    lons, lats = numpy.array(list(cities.values())).T
    ax.scatter(lons, lats, color='black', marker='o', s=8, zorder=6)
    texts = []
    for city, (x, y) in cities.items():
        t = ax.text(x, y, city, fontsize=city_font_size, color="black",
                    zorder=7)
        t.set_path_effects([
            path_effects.Stroke(linewidth=1.5, foreground="white"),
            path_effects.Normal()
        ])
        texts.append(t)
    try:
        from adjustText import adjust_text
        if texts:
            legend = ax.get_legend()
            # NOTE: the city markers are avoided anyway, since the texts
            # are anchored to them (avoid_self=True by default); they
            # cannot be passed as objects, since the extent of a scatter
            # with a single point is degenerate and adjustText would
            # fail with NaNs
            objects = [legend] if legend else None
            # Resolving city label overlaps is particularly slow when a
            # report repeats this step across several maps.
            # adjustText otherwise runs until it reaches zero overlap.  For
            # some city layouts that condition is never reached, leaving the
            # impact report running indefinitely.
            adjust_text(
                texts, ax=ax, objects=objects, force_text=(0.1, 0.2),
                time_lim=2.0)
    except ImportError:
        pass


@dataclass
class MapStyleConfig:
    """
    Encapsulates sizing, text fonts, and styling properties for rendering.
    """
    font_size: int = 18
    city_font_size: int = 10
    legend_font_size: int = 10
    title_font_size: int = 20
    figsize: tuple[float, float] = (10, 10)
    region_alpha: float = 0.7
    legend_digits: int = 0


@dataclass
class MapDataElements:
    """
    Groups optional geographical annotations, basemaps, and layout limits.
    """
    plot_title: str | None = None
    legend_title: str | None = None
    cities: dict[str, tuple[float, float]] | None = None
    x_limits: tuple[float, float] | None = None
    y_limits: tuple[float, float] | None = None
    basemap_path: str | Path | Any | None = None
    epicenter: tuple[float, float] | None = None
    rupture: Any = None  # if given, it is plotted with the epicenter
    scale_bar: bool = False


def _longitude_km_per_degree(latitude):
    # Distance along a WGS84 parallel for one longitude degree.
    semi_major_axis = 6378.137
    eccentricity_squared = 0.00669437999014
    lat_rad = math.radians(latitude)
    sin_lat = math.sin(lat_rad)
    prime_vertical = semi_major_axis / math.sqrt(
        1 - eccentricity_squared * sin_lat ** 2)
    return (prime_vertical * math.cos(lat_rad) * math.pi / 180)


def _overlay_scale_bar(ax):
    # Calibrate the scale at the map's central latitude.
    # Import lazily: matplotlib-scalebar is an impact-report dependency.
    from matplotlib_scalebar.scalebar import ScaleBar

    ymin, ymax = ax.get_ylim()
    km_per_degree = _longitude_km_per_degree((ymin + ymax) / 2)
    if km_per_degree <= 1e-6:
        return
    ax.add_artist(ScaleBar(
        km_per_degree, units='km', location='lower left',
        length_fraction=0.2, width_fraction=0.003,
        color='black', box_color='white', box_alpha=0.6,
        border_pad=0.5, font_properties={'size': 14},
        rotation='horizontal-only'))


def _overlay_event(ax, elements):
    # Plot the rupture surface (if available) and the epicenter.
    # Return the legend handles and the (lons, lats) to keep in view.
    handles, lons, lats = [], [], []
    if elements.rupture is not None:
        surface = elements.rupture.surface
        for surf in getattr(surface, 'surfaces', [surface]):
            slons, slats = surf.get_surface_boundaries()
            [handle] = ax.fill(
                slons, slats, facecolor='yellow', alpha=0.5,
                edgecolor='black', linewidth=1.2, zorder=10,
                label='Rupture')
            lons.append(slons)
            lats.append(slats)
        handles.append(handle)
    if elements.epicenter is not None:
        lon, lat = elements.epicenter
        handles.append(ax.scatter(
            lon, lat, marker='*', s=150, color='yellow',
            edgecolor='black', linewidth=1, zorder=11, label='Epicenter'
        ))
        lons.append([lon])
        lats.append([lat])
    if not handles:
        return handles, None
    return handles, (numpy.concatenate(lons), numpy.concatenate(lats))


def plot_variable(df, admin_boundaries, column, classifier, colors, *,
                  elements: MapDataElements = None,
                  style: MapStyleConfig = None):
    """
    Plot a classified geospatial variable with optional basemap
    and annotations.
    """
    import matplotlib.pyplot as plt
    import matplotlib.patches as mpatches

    # Fallback to defaults if no custom styles/elements are passed
    style = style or MapStyleConfig()
    elements = elements or MapDataElements()

    # Pre-process using the helper functions we built previously
    df, colors = _prepare_classified_data(
        df, admin_boundaries, column, classifier, colors)
    labels = _build_legend_labels(classifier, style.legend_digits)

    fig, ax = plt.subplots(figsize=style.figsize)

    # Plot each class with its corresponding color
    for i, color in enumerate(colors):
        subset = df[df["class"] == i]
        if not subset.empty:
            subset.plot(ax=ax, color=color, edgecolor="none",
                        alpha=style.region_alpha)

    event_handles, event_points = _overlay_event(ax, elements)

    # Create legend handles
    handles = [mpatches.Patch(color=col, label=lab)
               for col, lab in zip(colors, labels)]
    handles.extend(event_handles)

    ax.legend(handles=handles, title=elements.legend_title, framealpha=0.7,
              title_fontsize=style.font_size,
              fontsize=style.legend_font_size, loc="best")

    admin_boundaries.plot(ax=ax, alpha=0.4, edgecolor="black",
                          facecolor="none", linewidth=0.4)
    _resolve_limits(ax, elements.x_limits, elements.y_limits, event_points)
    # the basemap is cropped to the limits, so it must be added after them
    _overlay_basemap(ax, elements.basemap_path, df.crs)
    _overlay_cities(ax, elements.cities, style.city_font_size)
    if elements.scale_bar:
        _overlay_scale_bar(ax)

    if elements.plot_title:
        ax.set_title(elements.plot_title, fontsize=style.title_font_size)

    ax.set_xlabel("Longitude", fontsize=style.font_size)
    ax.set_ylabel("Latitude", fontsize=style.font_size)
    ax.set_aspect('equal', adjustable='box')
    fig.tight_layout()
    return fig, ax


def _overlay_region_names(ax, admin_boundaries, font_size):
    # Write the name of each region inside its visible part
    import matplotlib.patheffects as path_effects
    xmin, xmax = ax.get_xlim()
    ymin, ymax = ax.get_ylim()
    viewport = box(xmin, ymin, xmax, ymax)
    for geom, name in zip(admin_boundaries.geometry,
                          admin_boundaries['region_name']):
        if geom is None or not geom.intersects(viewport):
            continue
        pt = viewport_label_point(geom, viewport)
        if pt is None:
            continue
        txt = ax.text(pt.x, pt.y, name, ha='center', va='center',
                      fontsize=font_size, color='black', zorder=7,
                      clip_on=True)
        txt.set_path_effects([
            path_effects.Stroke(linewidth=2, foreground='white'),
            path_effects.Normal()])


def _plot_borders(admin_boundaries, style):
    # Create a figure with the borders of the regions (the basemap is
    # added by _add_map_decorations, after setting the viewport)
    import matplotlib.pyplot as plt
    fig, ax = plt.subplots(figsize=style.figsize)
    admin_boundaries.plot(ax=ax, edgecolor='black', facecolor='none',
                          linewidth=0.8)
    return fig, ax


def _add_map_decorations(fig, ax, elements, style, crs):
    # Add rupture/epicenter and legend, set the viewport and add the
    # basemap cropped to it, then add the scale bar, title and axis
    # labels, consistently with plot_variable
    # NOTE: the legend handles of the event are taken from _overlay_event,
    # which returns a single handle for a rupture with multiple surfaces
    handles = ax.get_legend_handles_labels()[0]
    event_handles, event_points = _overlay_event(ax, elements)
    handles.extend(event_handles)
    if handles:
        ax.legend(handles=handles, framealpha=0.7,
                  title=elements.legend_title,
                  title_fontsize=style.font_size,
                  fontsize=style.legend_font_size, loc='best')
    _resolve_limits(ax, elements.x_limits, elements.y_limits, event_points)
    _overlay_basemap(ax, elements.basemap_path, crs)
    if elements.scale_bar:
        _overlay_scale_bar(ax)
    if elements.plot_title:
        ax.set_title(elements.plot_title, fontsize=style.title_font_size)
    ax.set_xlabel("Longitude", fontsize=style.font_size)
    ax.set_ylabel("Latitude", fontsize=style.font_size)
    ax.set_aspect('equal', adjustable='box')
    fig.tight_layout()


def plot_region_names(admin_boundaries, *, elements: MapDataElements = None,
                      style: MapStyleConfig = None):
    """
    Plot the borders of the administrative regions and their names,
    with optional basemap, epicenter and scale bar.

    :param admin_boundaries: GeoDataFrame with a 'region_name' column
    :param elements: optional geographical annotations and limits
    :param style: optional sizing and styling properties
    :returns: the matplotlib figure and axis
    """
    style = style or MapStyleConfig()
    elements = elements or MapDataElements()
    fig, ax = _plot_borders(admin_boundaries, style)
    _add_map_decorations(fig, ax, elements, style, admin_boundaries.crs)
    _overlay_region_names(ax, admin_boundaries, style.city_font_size)
    return fig, ax


def plot_assets_map(lons, lats, admin_boundaries, *,
                    elements: MapDataElements = None,
                    style: MapStyleConfig = None):
    """
    Plot the locations of the assets over the borders of the
    administrative regions, with optional basemap, cities, epicenter
    and scale bar.

    :param lons: longitudes of the assets
    :param lats: latitudes of the assets
    :param admin_boundaries: GeoDataFrame with the regions to display
    :param elements: optional geographical annotations and limits
    :param style: optional sizing and styling properties
    :returns: the matplotlib figure and axis
    """
    style = style or MapStyleConfig()
    elements = elements or MapDataElements()
    fig, ax = _plot_borders(admin_boundaries, style)
    # many assets can share the same location: plot each location once
    lonlats = numpy.unique(numpy.column_stack([lons, lats]), axis=0)
    # bright orange contrasts with both land and sea; the markers shrink
    # as the number of locations grows, to limit overlaps, and the dark
    # edge is kept only while they are big enough not to hide the fill
    size = numpy.clip(120 / numpy.sqrt(len(lonlats)), 0.5, 12)
    points = ax.scatter(lonlats[:, 0], lonlats[:, 1], marker='o', s=size,
                        color='#ff7f00', edgecolor='black',
                        linewidth=0.4 if size >= 4 else 0, alpha=0.9,
                        zorder=5, label='Asset locations')
    _add_map_decorations(fig, ax, elements, style, admin_boundaries.crs)
    # once the viewport is set, keep only the visible locations (with a
    # margin for the markers at the edges), since there can be hundreds
    # of thousands of them; the marker size still depends on all of them
    xmin, xmax = ax.get_xlim()
    ymin, ymax = ax.get_ylim()
    xpad, ypad = (xmax - xmin) * .02, (ymax - ymin) * .02
    visible = ((lonlats[:, 0] >= xmin - xpad) &
               (lonlats[:, 0] <= xmax + xpad) &
               (lonlats[:, 1] >= ymin - ypad) &
               (lonlats[:, 1] <= ymax + ypad))
    points.set_offsets(lonlats[visible])
    # keep the marker in the legend readable, whatever the size in the map
    legend = ax.get_legend()
    for handle, text in zip(legend.legend_handles, legend.get_texts()):
        if text.get_text() == 'Asset locations':
            handle.set_sizes([30])
            handle.set_linewidth(0.4)
    _overlay_cities(ax, elements.cities, style.city_font_size)
    return fig, ax
