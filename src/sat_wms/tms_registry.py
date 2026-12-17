"""TileMatrixSet registry keyed by EPSG code and TMS identifier.

Pure data — no I/O, no HTTP. Built once at call time from the supported_crs
config list and cached for the lifetime of the process.
"""
import functools
import logging

import morecantile
import numpy as np
import pyproj
from pyproj import Transformer

log = logging.getLogger(__name__)

_BY_NAME: dict[str, morecantile.TileMatrixSet] = {}
_BY_EPSG: dict[int, morecantile.TileMatrixSet] = {}

# When an EPSG code has multiple morecantile built-in TMS, pick this one.
_PREFERRED_BUILTIN: dict[int, str] = {
    4326: "WGS1984Quad",
}

# Override the auto-computed extent for CRS where area_of_use corners project
# incorrectly (e.g., polar LAEA whose valid area spans the whole hemisphere).
_EXTENT_OVERRIDES: dict[int, tuple[float, float, float, float]] = {
    3575: (-5_400_000.0, -5_400_000.0, 5_400_000.0, 5_400_000.0),
}

# How many longitudes and latitudes of an area of use are projected to find its extent.
_EXTENT_SAMPLES = 73

# How far beyond its area of use the grid of a projection reaches, in degrees of longitude and latitude.
_EXTENT_MARGIN_DEGREES = 10.0

# Override the auto-generated TMS identifier for backward compatibility.
_ID_OVERRIDES: dict[int, str] = {
    3575: "NorthPolarLAEAEurope",
}


@functools.lru_cache(maxsize=None)
def _build_tms_for_epsg(epsg: int) -> morecantile.TileMatrixSet | None:
    """Build (and cache) a TileMatrixSet for the given EPSG code.

    Tries morecantile built-ins first; auto-generates from pyproj area_of_use otherwise.
    Returns None if the EPSG is unknown or has no usable area_of_use.
    """
    # --- Try morecantile built-ins ---
    candidates: list[str] = [
        name for name in morecantile.tms.list()
        if morecantile.tms.get(name).crs.to_epsg() == epsg
    ]
    if candidates:
        preferred = _PREFERRED_BUILTIN.get(epsg)
        name = preferred if preferred in candidates else candidates[0]
        return morecantile.tms.get(name)

    # --- Auto-generate from pyproj ---
    try:
        crs = pyproj.CRS.from_epsg(epsg)
    except pyproj.exceptions.CRSError:
        log.warning("Unknown EPSG:%s — skipped", epsg)
        return None

    tms_id = _ID_OVERRIDES.get(epsg, f"EPSG{epsg}")

    if epsg in _EXTENT_OVERRIDES:
        extent = _EXTENT_OVERRIDES[epsg]
    else:
        aou = crs.area_of_use
        if aou is None:
            log.warning("EPSG:%s has no area_of_use — skipped", epsg)
            return None
        extent = _compute_extent(crs, aou)
        if extent is None:
            log.warning("EPSG:%s extent could not be computed — skipped", epsg)
            return None

    return morecantile.TileMatrixSet.custom(
        extent=list(extent),
        crs=crs,
        minzoom=0,
        maxzoom=12,
        id=tms_id,
        title=f"{crs.name} (EPSG:{epsg})",
    )


def _compute_extent(
    crs: pyproj.CRS,
    aou: pyproj.aoi.AreaOfInterest,
) -> tuple[float, float, float, float] | None:
    """Project the area of use and its surroundings into *crs* and return the box around them.

    The area is widened by `_EXTENT_MARGIN_DEGREES` on each side: a view is not to be cut where the
    official area of a projection ends, a national grid shows the seas around the country as well.

    The whole area is sampled, not only its corners: in a polar projection the corners of an area
    that goes around the globe all lie on one meridian, and say nothing of the other side of the pole.
    """
    east = aou.east if aou.east > aou.west else aou.east + 360  # an area across the antimeridian
    west, east = aou.west - _EXTENT_MARGIN_DEGREES, east + _EXTENT_MARGIN_DEGREES
    if east - west > 360:
        west, east = -180.0, 180.0
    south, north = max(aou.south - _EXTENT_MARGIN_DEGREES, -90.0), min(aou.north + _EXTENT_MARGIN_DEGREES, 90.0)
    lons, lats = np.meshgrid(np.linspace(west, east, _EXTENT_SAMPLES), np.linspace(south, north, _EXTENT_SAMPLES))
    xs, ys = Transformer.from_crs(4326, crs, always_xy=True).transform(lons.ravel(), lats.ravel())
    usable = np.isfinite(xs) & np.isfinite(ys) & (np.abs(xs) < 1e10) & (np.abs(ys) < 1e10)
    if not usable.any():
        return None
    xs, ys = xs[usable], ys[usable]
    return float(xs.min()), float(ys.min()), float(xs.max()), float(ys.max())


def build_registry(supported_crs: list[str]) -> None:
    """Populate the registry from a list of 'EPSG:XXXX' strings.

    Safe to call multiple times; each call replaces the previous registry.
    """
    _BY_NAME.clear()
    _BY_EPSG.clear()
    for crs_str in supported_crs:
        epsg = int(crs_str.split(":")[1])
        tms = _build_tms_for_epsg(epsg)
        if tms is None:
            continue
        _BY_NAME[tms.id] = tms
        _BY_EPSG[epsg] = tms


def get_by_name(tms_id: str) -> morecantile.TileMatrixSet | None:
    """Return the TMS for the given identifier string, or None."""
    return _BY_NAME.get(tms_id)


def get_by_epsg(epsg: int) -> morecantile.TileMatrixSet | None:
    """Return the TMS for the given EPSG code, or None."""
    return _BY_EPSG.get(epsg)


def all_tms() -> list[morecantile.TileMatrixSet]:
    """Return all registered TileMatrixSets."""
    return list(_BY_NAME.values())
