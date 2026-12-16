"""A tile reads its scenes newest first, a few at a time, and stops once it has no gaps left."""
import numpy as np
import pytest
from rio_tiler.models import ImageData

from sat_wms import wmts
from sat_wms.config import config
from sat_wms.wmts import TileCoord, _composite_tiles

TILE = TileCoord("NorthPolarLAEAEurope", 5, 16, 22)


def _scene(value, covered=slice(None)):
    """A 4×4 one-band image of `value` that has data in the `covered` columns only."""
    mask = np.ones((1, 4, 4), dtype=bool)
    mask[:, :, covered] = False
    return ImageData(np.ma.MaskedArray(np.full((1, 4, 4), value, dtype="uint8"), mask=mask))


@pytest.fixture
def scenes(monkeypatch):
    """Serve the scenes put in the returned dict (by file path) and record the paths that are read."""
    images = {}
    read = []

    async def read_tile(fp, tms_id, x, y, z):
        read.append(fp)
        return images[fp]

    monkeypatch.setattr(wmts, "_read_tile", read_tile)
    images["read"] = read
    return images


@pytest.mark.asyncio
async def test_reading_stops_after_the_first_few_scenes_when_they_fill_the_tile(scenes):
    paths = [f"scene{n}" for n in range(10)]
    scenes.update({fp: _scene(n) for n, fp in enumerate(paths)})
    with config.set(tile_read_batch_size=4):
        _, read = await _composite_tiles(paths, TILE)
    assert scenes["read"] == paths[:4]
    assert read == 4


@pytest.mark.asyncio
async def test_reading_goes_on_while_the_tile_has_gaps(scenes):
    paths = [f"scene{n}" for n in range(10)]
    scenes.update({fp: _scene(n, covered=slice(0, 2)) for n, fp in enumerate(paths)})
    scenes["scene5"] = _scene(5, covered=slice(2, 4))
    with config.set(tile_read_batch_size=4):
        _, read = await _composite_tiles(paths, TILE)
    assert scenes["read"] == paths[:8]


@pytest.mark.asyncio
async def test_every_scene_is_read_when_the_tile_is_never_filled(scenes):
    paths = [f"scene{n}" for n in range(10)]
    scenes.update({fp: _scene(n, covered=slice(0, 2)) for n, fp in enumerate(paths)})
    with config.set(tile_read_batch_size=4):
        _, read = await _composite_tiles(paths, TILE)
    assert scenes["read"] == paths
    assert read is None


@pytest.mark.asyncio
async def test_the_newest_scene_stays_on_top_and_older_ones_fill_its_gaps(scenes):
    paths = [f"scene{n}" for n in range(6)]
    scenes.update({fp: _scene(n + 10) for n, fp in enumerate(paths)})
    scenes["scene0"] = _scene(10, covered=slice(0, 2))
    scenes["scene1"] = None  # the tile is outside this scene
    scenes["scene2"] = _scene(12, covered=slice(0, 3))
    scenes["scene3"] = _scene(13, covered=slice(0, 3))
    with config.set(tile_read_batch_size=2):
        image, read = await _composite_tiles(paths, TILE)
    assert image.array[0, 0].tolist() == [10, 10, 12, 14]
    assert scenes["read"] == paths[:6]


@pytest.mark.asyncio
async def test_the_number_of_scenes_read_at_a_time_can_be_configured(scenes):
    paths = [f"scene{n}" for n in range(10)]
    scenes.update({fp: _scene(n) for n, fp in enumerate(paths)})
    with config.set(tile_read_batch_size=7):
        _, read = await _composite_tiles(paths, TILE)
    assert scenes["read"] == paths[:7]


def test_few_scenes_are_read_at_a_time_by_default():
    assert config.get("tile_read_batch_size") == 4


@pytest.mark.asyncio
async def test_the_request_log_tells_how_many_scenes_were_read(scenes):
    from sat_wms import timings

    paths = [f"scene{n}" for n in range(10)]
    scenes.update({fp: _scene(n) for n, fp in enumerate(paths)})
    record = timings.start()
    with config.set(tile_read_batch_size=4):
        _, read = await _composite_tiles(paths, TILE)
    assert record.notes["read_scenes"] == 4
