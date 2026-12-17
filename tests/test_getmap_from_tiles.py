"""With ``getmap_from_tiles``, a map is put together from the tiles of the tile cache."""
from datetime import datetime, timedelta, timezone

import morecantile
import numpy as np
import pytest
from rasterio.io import MemoryFile
from rio_tiler.models import ImageData

from sat_wms import wmts
from sat_wms.config import config
from sat_wms.getmap import generate_map
from sat_wms.tms_registry import build_registry, get_by_epsg, get_by_name
from sat_wms.wmts import TileCoord, generate_tile

GRID = "NorthPolarLAEAEurope"
TIME = "2026-01-01T12:00:00Z"
WINDOW = timedelta(hours=96)


def _tile_image(x, y, z):
    """The image of a tile: each pixel tells its column and row in the whole grid, and the zoom level."""
    columns = np.broadcast_to((x * 256 + np.arange(256)) % 250, (256, 256))
    rows = np.broadcast_to(((y * 256 + np.arange(256)) % 250)[:, np.newaxis], (256, 256))
    data = np.stack([columns, rows, np.full((256, 256), z)]).astype("uint8")
    return ImageData(np.ma.MaskedArray(data, mask=np.zeros(data.shape, dtype=bool)))


class Catalogue:
    """A catalogue with one scene over everything, read through tiles that can be told apart."""

    def __init__(self, scene):
        """Start with the scene whose file is `scene`, no tile read yet and no tile without data."""
        self.scene = scene
        self.box = (-1e7, -1e7, 1e7, 1e7)
        self.read = []
        self.without_data = set()

    async def get_latest_time(self, _layer):
        """Tell when the newest scene is from."""
        return datetime(2026, 1, 1, 12, tzinfo=timezone.utc)

    async def get_map_assets(self, *_args, **_kwargs):
        """List the scene."""
        return [{"filename": self.scene, "bbox": self.box, "bbox_srid": 3575}]


@pytest.fixture
def catalogue(tmp_path, monkeypatch):
    """A catalogue of one scene, a tile cache, the tiles read recorded, and maps made from tiles."""
    build_registry(["EPSG:3575"])
    scenes = tmp_path / "scenes"
    scenes.mkdir()
    (scenes / "scene.tif").write_bytes(b"scene")
    catalogue = Catalogue(str(scenes / "scene.tif"))

    async def read_tile(fp, tms_id, x, y, z):
        catalogue.read.append((z, x, y))
        return None if (z, x, y) in catalogue.without_data else _tile_image(x, y, z)

    monkeypatch.setattr(wmts, "_read_tile", read_tile)
    with config.set(tile_cache_dir=str(tmp_path / "cache"), data_roots=[str(scenes)], getmap_from_tiles=True):
        yield catalogue


def _box(z, first_column, first_row, width, height, pixel_size=1.0):
    """The box of a map of `width` × `height` pixels starting at a pixel of the grid at zoom level `z`.

    `pixel_size` is the size of the pixels of the map, in pixels of the grid.
    """
    grid = get_by_name(GRID)
    origin = grid.xy_bounds(morecantile.Tile(0, 0, z))
    cell = grid.matrix(z).cellSize
    left = origin.left + first_column * cell
    top = origin.top - first_row * cell
    return left, top - height * pixel_size * cell, left + width * pixel_size * cell, top


async def _map(catalogue, box, width, height, **params):
    catalogue.read.clear()
    query = {"LAYERS": "sar-ice", "CRS": "EPSG:3575", "BBOX": ",".join(str(value) for value in box),
             "WIDTH": str(width), "HEIGHT": str(height), "FORMAT": "image/png", "TIME": TIME, **params}
    return await generate_map(catalogue, query, WINDOW)


def _pixels(response):
    """The bands of the image of a response, the last one being its opacity."""
    assert response.status_code == 200
    with MemoryFile(response.body) as memory, memory.open() as image:
        return image.read()


@pytest.mark.asyncio
async def test_a_map_on_the_grid_is_made_of_its_tiles(catalogue):
    """A map of exactly two tiles side by side shows them unchanged."""
    response = await _map(catalogue, _box(5, 22 * 256, 16 * 256, 512, 256), 512, 256)
    pixels = _pixels(response)
    assert pixels.shape == (4, 256, 512)
    assert sorted(catalogue.read) == [(5, 22, 16), (5, 23, 16)]
    expected = np.concatenate([_tile_image(22, 16, 5).array.data, _tile_image(23, 16, 5).array.data], axis=2)
    np.testing.assert_array_equal(pixels[:3], expected)
    assert (pixels[3] == 255).all()


@pytest.mark.asyncio
async def test_a_map_across_tiles_shows_the_right_part_of_each(catalogue):
    """A map that starts and ends inside tiles shows the pixels of the grid it lies over."""
    first_column, first_row = 22 * 256 + 100, 16 * 256 + 200
    pixels = _pixels(await _map(catalogue, _box(5, first_column, first_row, 300, 200), 300, 200))
    assert pixels.shape == (4, 200, 300)
    np.testing.assert_array_equal(pixels[0, 0], (first_column + np.arange(300)) % 250)
    np.testing.assert_array_equal(pixels[1, :, 0], (first_row + np.arange(200)) % 250)
    assert sorted(catalogue.read) == [(5, 22, 16), (5, 22, 17), (5, 23, 16), (5, 23, 17)]


@pytest.mark.asyncio
async def test_a_map_is_served_in_the_size_asked_for_whatever_its_resolution(catalogue):
    """Pixels 1.2 times those of the grid: each pixel of the map shows the pixel of the grid under its centre."""
    first_column, first_row = 22 * 256, 16 * 256
    pixels = _pixels(await _map(catalogue, _box(5, first_column, first_row, 400, 300, pixel_size=1.2), 400, 300))
    assert pixels.shape == (4, 300, 400)
    under = np.floor((np.arange(400) + 0.5) * 1.2).astype(int)
    np.testing.assert_array_equal(pixels[0, 10], (first_column + under) % 250)
    assert (pixels[2] == 5).all()


@pytest.mark.parametrize(("pixel_size", "zoom"), [(1.3, 5), (1.5, 4), (0.75, 5), (0.65, 6)])
@pytest.mark.asyncio
async def test_a_map_is_made_from_the_zoom_level_closest_to_its_resolution(catalogue, pixel_size, zoom):
    pixels = _pixels(await _map(catalogue, _box(5, 22 * 256, 16 * 256, 256, 256, pixel_size=pixel_size), 256, 256))
    assert (pixels[2] == zoom).all()
    assert {read[0] for read in catalogue.read} == {zoom}


@pytest.mark.asyncio
async def test_the_tiles_of_a_map_are_kept_for_the_tiles_service(catalogue):
    await _map(catalogue, _box(5, 22 * 256, 16 * 256, 512, 256), 512, 256)
    catalogue.read.clear()
    tile = await generate_tile(catalogue, "sar-ice", TileCoord(GRID, 5, 16, 23), WINDOW, time_str=TIME)
    assert tile.status_code == 200
    assert catalogue.read == []


@pytest.mark.asyncio
async def test_a_map_uses_the_tiles_already_kept(catalogue):
    await generate_tile(catalogue, "sar-ice", TileCoord(GRID, 5, 16, 22), WINDOW, time_str=TIME)
    await _map(catalogue, _box(5, 22 * 256, 16 * 256, 512, 256), 512, 256)
    assert catalogue.read == [(5, 23, 16)]
    await _map(catalogue, _box(5, 22 * 256 + 50, 16 * 256 + 50, 300, 100), 300, 100)
    assert catalogue.read == []


@pytest.mark.asyncio
async def test_a_map_is_transparent_where_its_tiles_have_no_data(catalogue):
    catalogue.without_data = {(5, 23, 16)}
    pixels = _pixels(await _map(catalogue, _box(5, 22 * 256, 16 * 256, 512, 256), 512, 256))
    assert (pixels[3, :, :256] == 255).all()
    assert (pixels[3, :, 256:] == 0).all()


@pytest.mark.asyncio
async def test_a_map_reaching_beyond_the_grid_is_transparent_there(catalogue):
    """Left of the first column of the grid there are no tiles, and no scene either: nothing is shown there."""
    catalogue.box = (-5e6, -5e6, 5e6, 5e6)
    pixels = _pixels(await _map(catalogue, _box(5, -100, 16 * 256, 300, 100), 300, 100))
    assert (pixels[3, :, :100] == 0).all()
    assert (pixels[3, :, 100:] == 255).all()
    np.testing.assert_array_equal(pixels[0, 0, 100:], np.arange(200) % 250)


@pytest.mark.asyncio
async def test_a_map_with_scenes_beyond_the_grid_is_read_from_the_scenes(catalogue, synth_mda):
    """Tiles would leave out what the scenes show outside the grid."""
    response = await _map(catalogue, _box(5, -100, 16 * 256, 300, 100), 300, 100)
    assert catalogue.read == []
    assert response.status_code in (200, 204)


@pytest.mark.asyncio
async def test_a_map_with_scenes_of_another_projection_beyond_the_grid_is_read_from_the_scenes(catalogue, synth_mda):
    """The scene is known by its box in another projection than the map, and lies outside the grid of the map."""
    catalogue.box = (430000, -3064000, 623000, -2697000)  # the Gulf of Bothnia, north of the Estonian grid
    with config.set(supported_crs=["EPSG:3575", "EPSG:3301"]):
        build_registry(["EPSG:3575", "EPSG:3301"])
        grid = get_by_epsg(3301)
        cell = grid.matrix(0).cellSize
        left, top = grid.xy_bbox.left, grid.xy_bbox.top + 300 * cell
        response = await _map(catalogue, (left, top - 400 * cell, left + 256 * cell, top), 256, 400, CRS="EPSG:3301")
    assert catalogue.read == []
    assert response.status_code in (200, 204)


@pytest.mark.asyncio
async def test_a_map_from_tiles_can_be_webp(catalogue):
    response = await _map(catalogue, _box(5, 22 * 256, 16 * 256, 512, 256), 512, 256, FORMAT="image/webp")
    assert response.media_type == "image/webp"
    pixels = _pixels(response)
    assert pixels.shape[1:] == (256, 512)
    assert abs(int(pixels[2].mean()) - 5) <= 2


@pytest.mark.asyncio
async def test_a_map_from_tiles_keeps_the_caching_headers_of_maps(catalogue):
    response = await _map(catalogue, _box(5, 22 * 256, 16 * 256, 512, 256), 512, 256)
    assert "max-age" in response.headers["cache-control"]


@pytest.mark.asyncio
async def test_a_map_finer_than_the_deepest_tiles_is_read_from_the_scenes(catalogue, synth_mda):
    """Tiles stretched to several times their size would lose the detail of the scenes."""
    grid = get_by_name(GRID)
    deepest = min(grid.maxzoom, int(config.get("wmts_max_zoom")))
    response = await _map(catalogue, _box(deepest, 0, 0, 64, 64, pixel_size=0.25), 64, 64)
    assert catalogue.read == []
    assert response.status_code in (200, 204)


@pytest.mark.asyncio
async def test_a_map_in_a_projection_without_tiles_is_read_from_the_scenes(catalogue, synth_mda):
    catalogue.read.clear()
    query = {"LAYERS": "sar-ice", "CRS": "EPSG:3857", "BBOX": "0,8000000,2000000,10000000", "WIDTH": "64",
             "HEIGHT": "64", "FORMAT": "image/png", "TIME": TIME}
    with config.set(data_roots=[]):
        response = await generate_map(synth_mda, query, WINDOW)
    assert response.status_code == 200
    assert catalogue.read == []


@pytest.mark.asyncio
async def test_maps_are_read_from_the_scenes_unless_asked_otherwise(catalogue, synth_mda):
    catalogue.read.clear()
    query = {"LAYERS": "sar-ice", "CRS": "EPSG:3575", "BBOX": "-1320000,-2781000,569250,245250", "WIDTH": "64",
             "HEIGHT": "64", "FORMAT": "image/png", "TIME": TIME}
    with config.set(getmap_from_tiles=False, data_roots=[]):
        response = await generate_map(synth_mda, query, WINDOW)
    assert response.status_code == 200
    assert catalogue.read == []


@pytest.mark.asyncio
async def test_a_map_is_refused_when_its_tiles_cannot_be_drawn_for_lack_of_room(catalogue, monkeypatch):
    """A tile turned away by the render queue turns the map away too, with the same answer."""
    from sat_wms import rendering

    async def busy(*_args, **_kwargs):
        raise rendering.ServerBusyError

    monkeypatch.setattr(wmts, "_render_tile_image", busy)
    catalogue.read.clear()
    query = {"LAYERS": "sar-ice", "CRS": "EPSG:3575", "WIDTH": "512", "HEIGHT": "256", "FORMAT": "image/png",
             "TIME": TIME, "BBOX": ",".join(str(value) for value in _box(5, 22 * 256, 16 * 256, 512, 256))}
    response = await generate_map(catalogue, query, WINDOW)
    assert response.status_code == 503


@pytest.mark.asyncio
async def test_the_request_log_tells_which_tiles_a_map_was_made_of(catalogue):
    """The zoom level and number of tiles, next to the time it took to get them and to put them together."""
    from sat_wms import timings

    record = timings.start()
    await _map(catalogue, _box(5, 22 * 256, 16 * 256, 512, 256), 512, 256)
    assert record.notes["zoom"] == 5
    assert record.notes["tiles"] == 2
    assert record.notes["scenes"] == 1
    assert {"tile_fetch", "stitch", "encode"} <= set(record.stages)
