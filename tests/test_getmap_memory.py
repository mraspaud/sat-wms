"""GetMap keeps its memory use in check, whatever the image size and the number of scenes."""
import threading
from datetime import timedelta

import numpy as np
import pytest
from rio_tiler.models import ImageData

import sat_wms.getmap as gm

BBOX = (-1320000.0, -2781000.0, 569250.0, 245250.0)
PARAMS = {"LAYERS": "any", "CRS": "EPSG:3575", "BBOX": ",".join(map(str, BBOX)), "WIDTH": "64", "HEIGHT": "64",
          "TIME": "2026-03-24T05:04:00Z"}


class _ScenesMDA:
    """Catalogue with a number of scenes that all cover the whole request."""

    def __init__(self, filenames):
        self.filenames = filenames

    async def get_latest_time(self, layer_name):
        return None

    async def get_map_assets(self, *args, **kwargs):
        return [{"filename": name, "bbox": BBOX, "bbox_srid": 3575} for name in self.filenames]


@pytest.fixture
def reads(monkeypatch):
    """Replace the file reads by full images, and report which files were read and how many at once."""
    log = {"files": [], "at_once": 0, "running": 0}

    async def fake_read(fp, bbox, crs, width, height):
        import asyncio
        log["files"].append(fp)
        log["running"] += 1
        log["at_once"] = max(log["at_once"], log["running"])
        await asyncio.sleep(0)
        log["running"] -= 1
        data = np.full((3, height, width), 128, dtype=np.uint8)
        return ImageData(np.ma.MaskedArray(data, np.zeros_like(data, dtype=bool)))

    monkeypatch.setattr(gm, "_read_one", fake_read)
    monkeypatch.setattr(gm, "_read_one_uncached", fake_read)
    return log


@pytest.mark.asyncio
async def test_reading_stops_once_the_image_is_complete(reads, monkeypatch):
    monkeypatch.setattr(gm, "_READ_BUDGET_PIXELS", 2 * 64 * 64)
    res = await gm.generate_map(_ScenesMDA([f"/data/{i}.tif" for i in range(12)]), PARAMS, timedelta(hours=1))
    assert res.status_code == 200
    assert reads["files"] == ["/data/0.tif", "/data/1.tif"]


@pytest.mark.asyncio
async def test_scenes_are_read_within_a_pixel_budget(reads, monkeypatch):
    monkeypatch.setattr(gm, "_READ_BUDGET_PIXELS", 3 * 64 * 64)
    monkeypatch.setattr(gm, "_merge_sub", lambda *args: None)  # never complete: every scene gets read
    await gm.generate_map(_ScenesMDA([f"/data/{i}.tif" for i in range(12)]), PARAMS, timedelta(hours=1))
    assert len(reads["files"]) == 12
    assert reads["at_once"] == 3


@pytest.mark.asyncio
async def test_a_scene_larger_than_the_budget_is_still_read(reads, monkeypatch):
    monkeypatch.setattr(gm, "_READ_BUDGET_PIXELS", 10)
    res = await gm.generate_map(_ScenesMDA(["/data/0.tif"]), PARAMS, timedelta(hours=1))
    assert res.body[:4] == b"\x89PNG"
    assert reads["files"] == ["/data/0.tif"]
    assert reads["at_once"] == 1


@pytest.mark.asyncio
async def test_small_reads_are_kept_for_reuse_and_large_ones_are_not(test_tif, monkeypatch):
    gm._read_one.cache_clear()
    monkeypatch.setattr(gm, "_CACHEABLE_PIXELS", 32 * 32)
    await gm.generate_map(_ScenesMDA([test_tif]), PARAMS, timedelta(hours=1))
    assert gm._read_one.cache_info().currsize == 0
    await gm.generate_map(_ScenesMDA([test_tif]), PARAMS | {"WIDTH": "32", "HEIGHT": "32"}, timedelta(hours=1))
    assert gm._read_one.cache_info().currsize == 1
    gm._read_one.cache_clear()


@pytest.mark.asyncio
async def test_an_empty_image_is_made_off_the_event_loop(monkeypatch):
    threads = []
    real = gm.empty_image

    def recording(*args):
        threads.append(threading.current_thread())
        return real(*args)

    monkeypatch.setattr(gm, "empty_image", recording)
    res = await gm.generate_map(_ScenesMDA([]), PARAMS, timedelta(hours=1))
    assert res.body[:4] == b"\x89PNG"
    assert threads
    assert threads[0] is not threading.current_thread()


def test_an_8k_screen_fits_the_default_image_size_limit():
    from sat_wms.config import config
    gm.parse_wms_params(PARAMS | {"WIDTH": "7680", "HEIGHT": "4320"})
    assert int(config.get("max_map_pixels")) >= 7680  # noqa: PLR2004
