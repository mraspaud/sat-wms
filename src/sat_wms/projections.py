"""Moving footprints between projections."""
import math
from functools import lru_cache

import shapely
from pyproj import Transformer


@lru_cache(maxsize=64)
def transformer(src_crs: str, dst_crs: str) -> Transformer:
    """Return the (cached) transformer between two projections, easting first."""
    return Transformer.from_crs(src_crs, dst_crs, always_xy=True)


def bounds_in(geometry, src_crs: str, dst_crs: str) -> tuple[float, float, float, float] | None:
    """Bounds (minx, miny, maxx, maxy) of the vertices of a geometry in another projection.

    Vertices that have no place in that projection are left out; None if none of them has.
    """
    coords = shapely.get_coordinates(geometry)
    xs, ys = coords[:, 0], coords[:, 1]
    if src_crs != dst_crs:
        xs, ys = transformer(src_crs, dst_crs).transform(xs, ys)
    points = [(x, y) for x, y in zip(xs, ys, strict=True) if math.isfinite(x) and math.isfinite(y)]
    if not points:
        return None
    xs, ys = zip(*points, strict=True)
    return float(min(xs)), float(min(ys)), float(max(xs)), float(max(ys))
