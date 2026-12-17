"""Keeping the tile cache within its size limit does not hold up the requests being served."""
import asyncio
import time
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest
from rio_tiler.models import ImageData

from sat_wms import tile_cache, wmts
from sat_wms.config import config
from sat_wms.tms_registry import build_registry
from sat_wms.wmts import TileCoord, generate_tile

WINDOW = timedelta(hours=96)
TIME = "2026-01-01T12:00:00Z"


class Catalogue:
    """A catalogue with one scene over everything."""

    def __init__(self, scene):
        """Keep the file of the scene."""
        self.scene = scene

    async def get_latest_time(self, _layer):
        """Tell when the newest scene is from."""
        return datetime(2026, 1, 1, 12, tzinfo=timezone.utc)

    async def get_map_assets(self, *_args, **_kwargs):
        """List the scene."""
        return [{"filename": self.scene, "bbox": (-1e7, -1e7, 1e7, 1e7), "bbox_srid": 3575}]


@pytest.fixture
def catalogue(tmp_path, monkeypatch):
    """A catalogue of one scene whose tiles are noise (about 200 kB each as PNG), and an empty tile cache."""
    build_registry(["EPSG:3575"])
    scenes = tmp_path / "scenes"
    scenes.mkdir()
    (scenes / "scene.tif").write_bytes(b"scene")
    noise = np.random.default_rng(0)

    async def read_tile(fp, tms_id, x, y, z):
        data = noise.integers(0, 255, (3, 256, 256), dtype="uint8")
        return ImageData(np.ma.MaskedArray(data, mask=np.zeros(data.shape, dtype=bool)))

    monkeypatch.setattr(wmts, "_read_tile", read_tile)
    monkeypatch.setattr(tile_cache, "_USAGE", {})
    with config.set(tile_cache_dir=str(tmp_path / "cache"), data_roots=[str(scenes)], tile_cache_max_size_mb=1):
        yield Catalogue(str(scenes / "scene.tif"))


async def _tile(catalogue, column):
    return await generate_tile(catalogue, "sar-ice", TileCoord("NorthPolarLAEAEurope", 5, 16, column), WINDOW,
                               time_str=TIME)


def _slow_walks(monkeypatch, seconds):
    """Make every walk of the cache directory take `seconds` longer, as on a large cache."""
    real = tile_cache._scan

    def slow(root):
        time.sleep(seconds)
        return real(root)

    monkeypatch.setattr(tile_cache, "_scan", slow)


async def _longest_standstill(while_doing):
    """Run `while_doing` and tell the longest time the server could not turn to anything else meanwhile."""
    longest = 0.0
    done = False

    async def watch():
        nonlocal longest
        while not done:
            before = time.perf_counter()
            await asyncio.sleep(0.005)
            longest = max(longest, time.perf_counter() - before - 0.005)

    watcher = asyncio.create_task(watch())
    result = await while_doing
    done = True
    await watcher
    return longest, result


@pytest.mark.asyncio
async def test_a_tile_is_answered_without_waiting_for_the_cache_to_be_measured(catalogue, monkeypatch):
    _slow_walks(monkeypatch, 0.5)
    started = time.perf_counter()
    response = await _tile(catalogue, 22)
    assert response.status_code == 200
    assert time.perf_counter() - started < 0.3


@pytest.mark.asyncio
async def test_other_requests_are_served_while_the_cache_is_measured(catalogue, monkeypatch):
    _slow_walks(monkeypatch, 0.5)
    standstill, response = await _longest_standstill(_tile(catalogue, 22))
    assert response.status_code == 200
    assert standstill < 0.2


@pytest.mark.asyncio
async def test_a_tile_just_drawn_is_found_in_the_cache_at_once(catalogue, monkeypatch):
    _slow_walks(monkeypatch, 0.5)
    first = await _tile(catalogue, 22)
    again = await _tile(catalogue, 22)
    assert again.body == first.body


@pytest.mark.asyncio
async def test_the_cache_of_the_tile_service_is_still_kept_within_its_limit(catalogue, tmp_path):
    """Ten tiles of about 200 kB in a cache of 1 MB: the oldest ones are removed, if a moment later."""
    for column in range(10, 20):
        assert (await _tile(catalogue, column)).status_code == 200
    cache = tmp_path / "cache"

    def size():
        return sum(file.stat().st_size for file in cache.rglob("*") if file.is_file())

    deadline = time.monotonic() + 5
    while size() > 1024 * 1024 and time.monotonic() < deadline:
        await asyncio.sleep(0.02)
    assert 0 < size() <= 1024 * 1024
