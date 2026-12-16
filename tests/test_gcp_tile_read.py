"""Tiles of scenes georeferenced by ground control points are warped onto the tile in one step."""
import math

import morecantile
import numpy as np
import pytest
import rasterio
from affine import Affine
from pyproj import Transformer
from rasterio.control import GroundControlPoint
from rasterio.crs import CRS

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
    """Where the pixels of the test scene really are, in EPSG:3575: a grid turned by 15° over the Bothnian Sea."""
    x0, y0 = Transformer.from_crs(4326, 3575, always_xy=True).transform(19.0, 62.0)
    return Affine.translation(x0, y0) * Affine.rotation(15) * Affine.scale(PIXEL, -PIXEL)


def _write_scene(path, *, nodata_rows=0, overviews=()):
    """Write a scene in satellite projection: no CRS, only ground control points in longitude and latitude."""
    rows, cols = np.mgrid[0:SIZE, 0:SIZE]
    data = (60 + 40 * np.sin(rows / 37.0) * np.cos(cols / 53.0)).astype("uint8")
    data[BLOCK] = 250
    data[:nodata_rows] = 0
    to_lonlat = Transformer.from_crs(3575, 4326, always_xy=True)
    gcps = []
    for row in np.linspace(0, SIZE, 9):
        for col in np.linspace(0, SIZE, 9):
            lon, lat = to_lonlat.transform(*(_scene_to_map() * (col, row)))
            gcps.append(GroundControlPoint(row=float(row), col=float(col), x=lon, y=lat))
    profile = {"driver": "GTiff", "height": SIZE, "width": SIZE, "count": 1, "dtype": "uint8", "tiled": True,
               "blockxsize": 256, "blockysize": 256, "nodata": 0 if nodata_rows else None}
    with rasterio.open(path, "w", **profile) as dataset:
        dataset.write(data, 1)
        dataset._set_gcps(gcps, CRS.from_epsg(4326))  # noqa: SLF001
        if overviews:
            dataset.build_overviews(list(overviews), rasterio.enums.Resampling.average)
    return str(path)


@pytest.fixture(scope="module")
def scene(tmp_path_factory):
    """A scene with overviews."""
    return _write_scene(tmp_path_factory.mktemp("gcp") / "scene.tif", overviews=(2, 4, 8))


def _tile_at(tms, col, row, zoom):
    """The tile holding a pixel of the scene."""
    lon, lat = Transformer.from_crs(3575, 4326, always_xy=True).transform(*(_scene_to_map() * (col, row)))
    return tms.tile(lon, lat, zoom)


def _scene_pixels(tms, tile):
    """The (column, row) in the scene of the centre of every pixel of a tile."""
    bounds = tms.xy_bounds(tile)
    size = (bounds.right - bounds.left) / 256
    rows, cols = np.mgrid[0:256, 0:256]
    return ~_scene_to_map() * (bounds.left + (cols + 0.5) * size, bounds.top - (rows + 0.5) * size)


def _in_scene(col, row, margin=0):
    return (col >= margin) & (col < SIZE - margin) & (row >= margin) & (row < SIZE - margin)


def _read(scene, tile):
    _read_tile.cache_clear()
    return _read_tile_sync(scene, TMS_ID, tile.x, tile.y, tile.z)


def _two_step(scene, tms, tile):
    """The earlier way of reading: a warped view of the whole scene, cut by the tile reader."""
    from rasterio.enums import Resampling
    from rasterio.transform import from_gcps
    from rasterio.vrt import WarpedVRT
    from rio_tiler.io import COGReader

    with rasterio.open(scene) as src:
        gcps, gcp_crs = src.gcps
        with WarpedVRT(src, src_crs=gcp_crs, src_transform=from_gcps(gcps), crs=tms.crs,
                       resampling=Resampling.bilinear, add_alpha=True) as view:
            with COGReader(scene, dataset=view, tms=tms) as cog:
                return cog.tile(tile.x, tile.y, tile.z, resampling_method="bilinear")


def test_the_scene_is_put_where_its_control_points_say(tms, scene):
    tile = _tile_at(tms, 660, 460, 8)
    image = _read(scene, tile)
    bright = image.array.filled(0)[0] > 200
    col, row = _scene_pixels(tms, tile)
    expected = (row >= BLOCK[0].start) & (row < BLOCK[0].stop) & (col >= BLOCK[1].start) & (col < BLOCK[1].stop)
    assert expected.sum() > 1000
    assert (bright & expected).sum() / (bright | expected).sum() > 0.93


def test_the_image_has_the_crs_and_bounds_of_the_tile(tms, scene):
    tile = _tile_at(tms, 660, 460, 8)
    image = _read(scene, tile)
    assert image.array.shape == (1, 256, 256)
    assert image.crs == tms.crs
    assert tuple(image.bounds) == pytest.approx(tuple(tms.xy_bounds(tile)))


@pytest.mark.parametrize("zoom", [5, 7, 8, 10])
def test_it_gives_the_same_image_as_the_two_step_read(tms, scene, zoom):
    tile = _tile_at(tms, 660, 460, zoom)
    image, before = _read(scene, tile), _two_step(scene, tms, tile)
    has_data, had_data = ~image.array.mask[0], ~before.array.mask[0]
    assert np.mean(has_data != had_data) < 0.01
    both = has_data & had_data
    difference = np.abs(image.array.data[0][both].astype(int) - before.array.data[0][both].astype(int))
    assert difference.mean() < 3


def test_the_part_of_a_tile_outside_the_scene_has_no_data(tms, scene):
    tile = _tile_at(tms, 0, 0, 8)  # the tile of the corner of the scene
    image = _read(scene, tile)
    col, row = _scene_pixels(tms, tile)
    inside, outside = _in_scene(col, row, margin=3), ~_in_scene(col, row, margin=-3)
    assert inside.sum() > 1000
    assert outside.sum() > 1000
    assert not image.array.mask[0][inside].any()
    assert image.array.mask[0][outside].all()


def test_a_tile_outside_the_scene_gives_nothing(tms, scene):
    inside = _tile_at(tms, 512, 512, 8)
    far = morecantile.Tile(inside.x + 5, inside.y + 5, 8)
    assert _read(scene, far) is None


def test_pixels_without_data_in_the_scene_have_no_data_in_the_tile(tms, tmp_path):
    scene = _write_scene(tmp_path / "nodata.tif", nodata_rows=300)
    tile = _tile_at(tms, 512, 300, 8)
    image = _read(scene, tile)
    col, row = _scene_pixels(tms, tile)
    empty, filled = _in_scene(col, row, margin=3) & (row < 297), _in_scene(col, row, margin=3) & (row > 303)
    assert empty.sum() > 1000
    assert filled.sum() > 1000
    assert image.array.mask[0][empty].all()
    assert not image.array.mask[0][filled].any()


@pytest.mark.parametrize(("zoom", "level"), [(10, None), (8, None), (7, 0), (6, 1), (5, 2), (3, 2)])
def test_the_scene_is_read_at_the_overview_that_fits_the_tile(tms, scene, zoom, level, monkeypatch):
    """The coarsest overview whose pixels are not larger than those of the tile is read.

    The scene has 100 m pixels and overviews of 200, 400 and 800 m; tiles have 165 m pixels at zoom 8,
    330 m at zoom 7, 659 m at zoom 6 and 1318 m at zoom 5.
    """
    opened = []
    real_open = rasterio.open

    def spy(path, *args, **kwargs):
        opened.append(kwargs.get("overview_level"))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(rasterio, "open", spy)
    _read(scene, _tile_at(tms, 512, 512, zoom))
    assert opened[-1] == level


def test_the_scene_is_warped_once_and_not_through_a_warped_view(tms, scene, monkeypatch):
    def no_view(*args, **kwargs):
        raise AssertionError("a warped view of the scene was made")

    monkeypatch.setattr(rasterio.vrt, "WarpedVRT", no_view)
    assert _read(scene, _tile_at(tms, 512, 512, 8)) is not None


def test_a_missing_scene_gives_nothing(tms):
    assert _read("/nonexistent/scene.tif", morecantile.Tile(1, 1, 3)) is None


def test_a_scene_with_a_crs_is_still_read_by_the_tile_reader(tms, tmp_path):
    path = str(tmp_path / "plain.tif")
    transform = _scene_to_map()
    grid = Affine(PIXEL, 0, transform.c, 0, -PIXEL, transform.f)
    with rasterio.open(path, "w", driver="GTiff", height=256, width=256, count=1, dtype="uint8",
                       crs="EPSG:3575", transform=grid) as dataset:
        dataset.write(np.full((256, 256), 77, "uint8"), 1)
    lon, lat = Transformer.from_crs(3575, 4326, always_xy=True).transform(grid.c + 12800, grid.f - 12800)
    image = _read(path, tms.tile(lon, lat, 9))
    assert math.isclose(float(image.array.max()), 77)
