"""A cached tile is kept for as long as the scenes it was drawn from are the newest ones over it."""
import os
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest
from rio_tiler.models import ImageData

from sat_wms import rendering, wmts
from sat_wms.config import config
from sat_wms.tms_registry import build_registry
from sat_wms.wmts import TileCoord, generate_tile

TILE = TileCoord("NorthPolarLAEAEurope", 5, 16, 22)


def _scene(value, columns):
    """A 256×256 image of `value` with data in `columns` only."""
    mask = np.ones((1, 256, 256), dtype=bool)
    mask[:, :, columns] = False
    return ImageData(np.ma.MaskedArray(np.full((1, 256, 256), value, dtype="uint8"), mask=mask))


COVERAGE = {"full": slice(None), "left": slice(0, 128), "right": slice(128, 256)}


class Catalogue:
    """A catalogue whose scenes, newest first, can be changed between requests."""

    def __init__(self, folder):
        """Start without scenes; `folder` is where the files of the scenes are made."""
        self.folder = folder
        self.scenes = []

    def show(self, *names):
        """Set the scenes over the tile, newest first; a name starts with what the scene covers."""
        self.scenes = []
        for name in names:
            path = self.folder / f"{name}.tif"
            if not path.exists():
                path.write_bytes(name.encode())
            self.scenes.append(str(path))

    async def get_latest_time(self, _layer):
        """Tell when the newest scene is from."""
        return datetime(2026, 1, 1, 12, tzinfo=timezone.utc)

    async def get_map_assets(self, *_args, **_kwargs):
        """List the scenes over the tile."""
        return [{"filename": path, "bbox": (-1e7, -1e7, 1e7, 1e7), "bbox_srid": 3575} for path in self.scenes]


@pytest.fixture
def catalogue(tmp_path, monkeypatch):
    """A catalogue of scenes with files in the data roots, a tile cache, and a record of the scenes read."""
    build_registry(["EPSG:3575"])
    scenes = tmp_path / "scenes"
    scenes.mkdir()
    catalogue = Catalogue(scenes)
    catalogue.read = []

    async def read_tile(fp, tms_id, x, y, z):
        name = os.path.basename(fp)
        catalogue.read.append(name.removesuffix(".tif"))
        return _scene(sum(name.encode()) % 200 + 1, COVERAGE[name.split("_")[0]])

    monkeypatch.setattr(wmts, "_read_tile", read_tile)
    with config.set(tile_cache_dir=str(tmp_path / "cache"), tile_read_batch_size=1, data_roots=[str(scenes)]):
        yield catalogue


async def _tile(catalogue, **kwargs):
    catalogue.read.clear()
    return await generate_tile(catalogue, "sar-ice", TILE, timedelta(hours=96), time_str="2026-01-01T12:00:00Z",
                               **kwargs)


@pytest.mark.asyncio
async def test_a_tile_filled_by_the_newest_scene_stays_cached_when_an_older_scene_leaves(catalogue):
    catalogue.show("full_new", "full_old", "full_older")
    first = await _tile(catalogue)
    assert catalogue.read == ["full_new"]
    catalogue.show("full_new", "full_old")
    again = await _tile(catalogue)
    assert catalogue.read == []
    assert again.body == first.body


@pytest.mark.asyncio
async def test_it_stays_cached_when_the_time_window_shows_more_old_scenes(catalogue):
    catalogue.show("full_new")
    first = await _tile(catalogue)
    catalogue.show("full_new", "full_old", "left_older")
    again = await _tile(catalogue)
    assert catalogue.read == []
    assert again.body == first.body


@pytest.mark.asyncio
async def test_it_is_drawn_again_when_a_newer_scene_arrives(catalogue):
    catalogue.show("full_new", "full_old")
    first = await _tile(catalogue)
    catalogue.show("full_newest", "full_new", "full_old")
    again = await _tile(catalogue)
    assert catalogue.read == ["full_newest"]
    assert again.body != first.body


@pytest.mark.asyncio
async def test_a_tile_drawn_from_two_scenes_is_kept_while_those_two_are_on_top(catalogue):
    catalogue.show("left_a", "right_b", "full_c", "full_d")
    first = await _tile(catalogue)
    assert catalogue.read == ["left_a", "right_b"]
    catalogue.show("left_a", "right_b", "full_d")
    again = await _tile(catalogue)
    assert catalogue.read == []
    assert again.body == first.body


@pytest.mark.asyncio
async def test_it_is_drawn_again_when_one_of_the_scenes_it_was_drawn_from_leaves(catalogue):
    catalogue.show("left_a", "right_b", "full_c")
    first = await _tile(catalogue)
    catalogue.show("left_a", "full_c")
    again = await _tile(catalogue)
    assert catalogue.read == ["left_a", "full_c"]
    assert again.body != first.body


@pytest.mark.asyncio
async def test_a_tile_with_gaps_is_drawn_again_when_the_scenes_over_it_change(catalogue):
    catalogue.show("left_a", "left_b")
    await _tile(catalogue)
    await _tile(catalogue)
    assert catalogue.read == []
    catalogue.show("left_a", "left_b", "right_c")
    await _tile(catalogue)
    assert catalogue.read == ["left_a", "left_b", "right_c"]


@pytest.mark.asyncio
async def test_it_is_drawn_again_when_the_file_of_its_scene_changes(catalogue):
    catalogue.show("full_new", "full_old")
    await _tile(catalogue)
    with open(catalogue.scenes[0], "ab") as scene:
        scene.write(b"processed again")
    await _tile(catalogue)
    assert catalogue.read == ["full_new"]


@pytest.mark.asyncio
async def test_a_tile_carries_a_fingerprint_that_is_the_same_from_the_cache(catalogue):
    catalogue.show("full_new", "full_old")
    first = await _tile(catalogue)
    again = await _tile(catalogue)
    assert first.headers["etag"].startswith('"')
    assert first.headers["etag"].endswith('"')
    assert again.headers["etag"] == first.headers["etag"]


@pytest.mark.asyncio
async def test_the_fingerprint_changes_with_the_scenes_drawn_and_with_the_format(catalogue):
    catalogue.show("full_new", "full_old")
    png = await _tile(catalogue)
    webp = await _tile(catalogue, fmt="WEBP")
    catalogue.show("full_newest", "full_new")
    newer = await _tile(catalogue)
    assert len({png.headers["etag"], webp.headers["etag"], newer.headers["etag"]}) == 3


@pytest.mark.asyncio
async def test_a_browser_that_has_the_tile_is_told_so_without_getting_it_again(catalogue, monkeypatch):
    catalogue.show("full_new", "full_old", "full_older")
    first = await _tile(catalogue)
    catalogue.show("full_new", "full_old")  # an older scene left: the tile is still the same
    monkeypatch.setattr(wmts.TileCache, "get", lambda *args, **kwargs: pytest.fail("the cache was read"))
    again = await _tile(catalogue, if_none_match=first.headers["etag"])
    assert again.status_code == 304
    assert again.body == b""
    assert again.headers["etag"] == first.headers["etag"]
    assert again.headers["cache-control"] == first.headers["cache-control"]
    assert catalogue.read == []


@pytest.mark.asyncio
@pytest.mark.parametrize("header", ["W/{etag}", '"something-else", {etag}', " {etag} "])
async def test_the_fingerprint_is_found_however_the_browser_writes_it(catalogue, header):
    catalogue.show("full_new")
    first = await _tile(catalogue)
    again = await _tile(catalogue, if_none_match=header.format(etag=first.headers["etag"]))
    assert again.status_code == 304


@pytest.mark.asyncio
async def test_a_browser_with_an_outdated_tile_gets_the_new_one(catalogue):
    catalogue.show("full_new", "full_old")
    first = await _tile(catalogue)
    catalogue.show("full_newest", "full_new", "full_old")
    again = await _tile(catalogue, if_none_match=first.headers["etag"])
    assert again.status_code == 200
    assert again.body
    assert again.headers["etag"] != first.headers["etag"]


@pytest.mark.asyncio
async def test_a_png_fingerprint_does_not_stand_for_the_webp_tile(catalogue):
    catalogue.show("full_new")
    png = await _tile(catalogue)
    webp = await _tile(catalogue, fmt="WEBP", if_none_match=png.headers["etag"])
    assert webp.status_code == 200


@pytest.mark.asyncio
async def test_an_empty_tile_has_a_fingerprint_too(catalogue):
    catalogue.show()
    first = await _tile(catalogue)
    again = await _tile(catalogue, if_none_match=first.headers["etag"])
    assert again.status_code == 304
    catalogue.show("full_new")
    filled = await _tile(catalogue, if_none_match=first.headers["etag"])
    assert filled.status_code == 200
    assert filled.body != first.body


def test_the_empty_tile_is_made_once(monkeypatch):
    rendering.empty_image.cache_clear()
    made = []
    render = ImageData.render
    monkeypatch.setattr(ImageData, "render", lambda self, **kwargs: made.append(kwargs) or render(self, **kwargs))
    first = rendering.empty_image(256, 256, "WEBP")
    assert rendering.empty_image(256, 256, "WEBP") is first
    assert len(made) == 1


def test_the_tile_address_passes_the_fingerprint_of_the_browser_on(local_mda):
    from fastapi.testclient import TestClient

    from sat_wms.app import app
    app.state.mda = local_mda
    wmts_client = TestClient(app)
    address = "/6h/wmts/true_color_day/NorthPolarLAEAEurope/3/4/3?time=2026-03-24T06:00:00Z"
    first = wmts_client.get(address)
    assert first.status_code == 200
    again = wmts_client.get(address, headers={"If-None-Match": first.headers["etag"]})
    assert again.status_code == 304
    key_value = ("/6h/wmts/?SERVICE=WMTS&REQUEST=GetTile&LAYER=true_color_day&TILEMATRIXSET=NorthPolarLAEAEurope"
                 "&TILEMATRIX=3&TILEROW=4&TILECOL=3&FORMAT=image/png&TIME=2026-03-24T06:00:00Z")
    assert wmts_client.get(key_value, headers={"If-None-Match": first.headers["etag"]}).status_code == 304


@pytest.mark.asyncio
async def test_a_tile_is_kept_under_the_scenes_that_fill_it_however_many_are_read_at_a_time(catalogue):
    with config.set(tile_read_batch_size=4):
        catalogue.show("full_new", "full_old", "full_older")
        first = await _tile(catalogue)
        catalogue.show("full_new", "full_other")
        again = await _tile(catalogue)
    assert catalogue.read == []
    assert again.body == first.body
