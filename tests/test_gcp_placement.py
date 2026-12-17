"""A scene georeferenced by ground control points is put exactly where its control points say."""
import numpy as np
import pytest
import rasterio
from affine import Affine
from pyproj import Transformer
from rasterio.control import GroundControlPoint
from rasterio.crs import CRS

from sat_wms.rendering import read_cog
from sat_wms.tms_registry import build_registry, get_by_name
from sat_wms.wmts import _read_tile, _read_tile_sync

TMS_ID = "NorthPolarLAEAEurope"
SIZE = 1024
PIXEL = 100.0  # metres
BLOCK = (slice(400, 520), slice(600, 720))  # rows, columns of a bright square in the scene


@pytest.fixture(scope="module")
def tms():
    """The polar tile grid."""
    build_registry(["EPSG:3575"])
    return get_by_name(TMS_ID)


def _scene_to_map():
    """Where the pixels of the scene really are, in EPSG:3575: over the Chukchi Sea, across 180° of longitude."""
    x0, y0 = Transformer.from_crs(4326, 3575, always_xy=True).transform(179.0, 72.0)
    return Affine.translation(x0, y0) * Affine.rotation(160) * Affine.scale(PIXEL, -PIXEL)


@pytest.fixture(scope="module")
def scene(tmp_path_factory):
    """A scene without CRS, its control points in longitude and latitude on both sides of the antimeridian."""
    rows, cols = np.mgrid[0:SIZE, 0:SIZE]
    data = (60 + 40 * np.sin(rows / 37.0) * np.cos(cols / 53.0)).astype("uint8")
    data[BLOCK] = 250
    to_lonlat = Transformer.from_crs(3575, 4326, always_xy=True)
    gcps = []
    for row in np.linspace(0, SIZE, 9):
        for col in np.linspace(0, SIZE, 9):
            lon, lat = to_lonlat.transform(*(_scene_to_map() * (col, row)))
            gcps.append(GroundControlPoint(row=float(row), col=float(col), x=lon, y=lat))
    lons = [gcp.x for gcp in gcps]
    assert min(lons) < -179  # the scene does lie across the antimeridian
    assert max(lons) > 179
    path = tmp_path_factory.mktemp("antimeridian") / "scene.tif"
    profile = {"driver": "GTiff", "height": SIZE, "width": SIZE, "count": 1, "dtype": "uint8", "tiled": True,
               "blockxsize": 256, "blockysize": 256}
    with rasterio.open(path, "w", **profile) as dataset:
        dataset.write(data, 1)
        dataset._set_gcps(gcps, CRS.from_epsg(4326))  # noqa: SLF001
    return str(path)


def test_a_scene_across_the_antimeridian_is_put_where_its_control_points_say(tms, scene):
    lon, lat = Transformer.from_crs(3575, 4326, always_xy=True).transform(*(_scene_to_map() * (660, 460)))
    tile = tms.tile(lon, lat, 8)
    _read_tile.cache_clear()
    image = _read_tile_sync(scene, TMS_ID, tile.x, tile.y, tile.z)
    assert image is not None
    bright = image.array.filled(0)[0] > 200
    bounds = tms.xy_bounds(tile)
    size = (bounds.right - bounds.left) / 256
    rows, cols = np.mgrid[0:256, 0:256]
    col, row = ~_scene_to_map() * (bounds.left + (cols + 0.5) * size, bounds.top - (rows + 0.5) * size)
    expected = (row >= BLOCK[0].start) & (row < BLOCK[0].stop) & (col >= BLOCK[1].start) & (col < BLOCK[1].stop)
    assert expected.sum() > 1000
    assert (bright & expected).sum() / (bright | expected).sum() > 0.93


def _bent(col, row):
    """Where a pixel of the bent scene really is, in EPSG:3575: a swath near the pole that winds by 3 km."""
    x0, y0 = Transformer.from_crs(4326, 3575, always_xy=True).transform(-30.0, 85.0)
    along = Affine.translation(x0, y0) * Affine.rotation(40) * Affine.scale(PIXEL, -PIXEL)
    x, y = along * (col, row)
    return x + 3000 * np.sin(row / SIZE * 4 * np.pi), y + 3000 * np.sin(col / SIZE * 4 * np.pi)


def test_a_bent_scene_is_put_where_its_control_points_say(tms, tmp_path):
    """Each control point is honoured, not only the general lie of them: a bright square on one is drawn there."""
    to_lonlat = Transformer.from_crs(3575, 4326, always_xy=True)
    gcps = []
    for row in np.linspace(0, SIZE, 17):
        for col in np.linspace(0, SIZE, 17):
            lon, lat = to_lonlat.transform(*_bent(col, row))
            gcps.append(GroundControlPoint(row=float(row), col=float(col), x=lon, y=lat))
    data = np.full((SIZE, SIZE), 60, "uint8")
    marked = (704, 320)  # row and column of a control point
    data[marked[0] - 10:marked[0] + 10, marked[1] - 10:marked[1] + 10] = 250
    profile = {"driver": "GTiff", "height": SIZE, "width": SIZE, "count": 1, "dtype": "uint8"}
    with rasterio.open(tmp_path / "bent.tif", "w", **profile) as dataset:
        dataset.write(data, 1)
        dataset._set_gcps(gcps, CRS.from_epsg(4326))  # noqa: SLF001

    x, y = _bent(marked[1], marked[0])
    half = 8000.0
    box = (x - half, y - half, x + half, y + half)
    image = read_cog(str(tmp_path / "bent.tif"), tms.rasterio_crs, box, 256, 256, None)
    rows, cols = np.nonzero(image.array.filled(0)[0] > 200)
    size = 2 * half / 256
    drawn_at = x - half + (cols.mean() + 0.5) * size, y + half - (rows.mean() + 0.5) * size
    assert np.hypot(drawn_at[0] - x, drawn_at[1] - y) < PIXEL
