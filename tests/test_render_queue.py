"""Requests nobody waits for any more are not rendered, and the queue for a render slot is bounded."""
import asyncio
from datetime import timedelta

import numpy as np
import pytest
from rio_tiler.models import ImageData

import sat_wms.getmap as gm
import sat_wms.wmts as wmts
from sat_wms import rendering
from sat_wms.config import config
from sat_wms.wmts import TileCoord

BBOX = (-1320000.0, -2781000.0, 569250.0, 245250.0)
PARAMS = {"LAYERS": "any", "CRS": "EPSG:3575", "BBOX": ",".join(map(str, BBOX)), "WIDTH": "64", "HEIGHT": "64",
          "TIME": "2026-03-24T05:04:00Z"}
TILE = TileCoord("NorthPolarLAEAEurope", 0, 0, 0)


class _ScenesMDA:
    def __init__(self, count=1):
        self.count = count

    async def get_latest_time(self, layer_name):
        return None

    async def get_map_assets(self, *args, **kwargs):
        return [{"filename": f"/data/{i}.tif", "bbox": BBOX, "bbox_srid": 3575} for i in range(self.count)]


async def _gone():
    return True


async def _still_there():
    return False


def _image(width=64, height=64):
    data = np.full((3, height, width), 128, dtype=np.uint8)
    return ImageData(np.ma.MaskedArray(data, np.zeros_like(data, dtype=bool)))


@pytest.fixture
def renders(monkeypatch):
    """One render slot, and file reads that wait until they are released."""
    from sat_wms.config import get_supported_crs
    from sat_wms.tms_registry import build_registry
    build_registry(get_supported_crs())
    state = {"started": 0, "release": asyncio.Event()}

    async def read(fp, bbox, crs, width, height):
        state["started"] += 1
        await state["release"].wait()
        return _image(width, height)

    async def read_tile(fp, tms_id, x, y, z):
        state["started"] += 1
        await state["release"].wait()
        return _image(256, 256)

    monkeypatch.setattr(rendering, "RENDER_SEM", asyncio.Semaphore(1))
    monkeypatch.setattr(gm, "_read_one", read)
    monkeypatch.setattr(gm, "_read_one_uncached", read)
    monkeypatch.setattr(wmts, "_read_tile", read_tile)
    monkeypatch.setattr(wmts, "_validate_assets_and_compute_key", lambda assets: (assets, ["key"] * (len(assets) + 1)))
    return state


async def _settle():
    for _ in range(20):
        await asyncio.sleep(0)


def _getmap(client_gone=None):
    return gm.generate_map(_ScenesMDA(), PARAMS, timedelta(hours=1), client_gone=client_gone)


def _gettile(client_gone=None):
    return wmts.generate_tile(_ScenesMDA(), "any", TILE, timedelta(hours=1), client_gone=client_gone)


@pytest.mark.asyncio
@pytest.mark.parametrize("request_", [_getmap, _gettile])
async def test_a_request_whose_client_left_while_it_waited_is_not_rendered(renders, request_):
    first = asyncio.create_task(request_(_still_there))
    await _settle()
    abandoned = asyncio.create_task(request_(_gone))
    await _settle()
    renders["release"].set()
    assert (await first).status_code == 200
    assert (await abandoned).status_code == 499  # noqa: PLR2004
    assert renders["started"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("request_", [_getmap, _gettile])
async def test_a_request_whose_client_is_still_there_is_rendered(renders, request_):
    renders["release"].set()
    assert (await request_(_still_there)).status_code == 200
    assert (await request_()).status_code == 200


@pytest.mark.asyncio
async def test_getmap_stops_reading_scenes_when_its_client_leaves(renders, monkeypatch):
    monkeypatch.setattr(gm, "_READ_BUDGET_PIXELS", 64 * 64)  # one scene per batch
    monkeypatch.setattr(gm, "_merge_sub", lambda *args: None)  # never complete
    renders["release"].set()
    answers = iter([False, False, True])

    async def leaves_during_the_second_read():
        return next(answers)

    res = await gm.generate_map(_ScenesMDA(count=10), PARAMS, timedelta(hours=1),
                                client_gone=leaves_during_the_second_read)
    assert res.status_code == 499  # noqa: PLR2004
    assert renders["started"] == 2  # noqa: PLR2004


@pytest.mark.asyncio
@pytest.mark.parametrize("request_", [_getmap, _gettile])
async def test_requests_beyond_the_waiting_limit_are_told_to_come_back(renders, request_):
    with config.set(max_waiting_renders=2):
        rendering_now = asyncio.create_task(request_())
        await _settle()
        waiting = [asyncio.create_task(request_()) for _ in range(2)]
        await _settle()
        refused = await request_()
        assert refused.status_code == 503  # noqa: PLR2004
        assert refused.headers["Retry-After"] == "1"
        assert refused.headers["Cache-Control"] == "no-store"
        renders["release"].set()
        assert [(await task).status_code for task in [rendering_now, *waiting]] == [200, 200, 200]
        assert (await request_()).status_code == 200


@pytest.mark.asyncio
async def test_no_request_is_refused_when_no_waiting_limit_is_set(renders):
    tasks = [asyncio.create_task(_getmap()) for _ in range(30)]
    await _settle()
    renders["release"].set()
    assert {(await task).status_code for task in tasks} == {200}


@pytest.mark.asyncio
async def test_a_free_render_slot_is_never_refused(renders):
    with config.set(max_waiting_renders=1):
        renders["release"].set()
        for _ in range(5):
            assert (await _getmap()).status_code == 200


def test_the_endpoints_watch_for_the_client_leaving(monkeypatch, local_mda):
    from fastapi.testclient import TestClient

    import sat_wms.app as app_module
    seen = []

    async def fake(*args, client_gone=None, **kwargs):
        seen.append(await client_gone())
        from fastapi import Response
        return Response(status_code=200)

    monkeypatch.setattr(app_module, "generate_tile", fake)
    monkeypatch.setattr(gm, "generate_map", fake)
    app_module.app.state.mda = local_mda
    client = TestClient(app_module.app)
    client.get("/48h/wmts/any/NorthPolarLAEAEurope/0/0/0")
    client.get("/48h/wmts", params={"REQUEST": "GetTile", "LAYER": "a", "TILEMATRIXSET": "x", "TILEMATRIX": "0",
                                    "TILEROW": "0", "TILECOL": "0"})
    client.get("/48h/", params={"REQUEST": "GetMap"})
    assert seen == [False, False, False]


async def _call_app(path, receive):
    """Call the ASGI app directly, so that the test decides what the server reports about the connection."""
    import sat_wms.app as app_module
    sent = []

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET", "scheme": "http",
             "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "", "headers": [],
             "server": ("testserver", 80), "client": ("testclient", 50000)}
    await app_module.app(scope, receive, send)
    return sent


@pytest.mark.asyncio
async def test_a_closed_connection_is_seen_through_the_whole_application(monkeypatch, local_mda):
    """Middleware must not hide from the handlers that the client has left."""
    import sat_wms.app as app_module
    seen = []

    async def fake(*args, client_gone=None, **kwargs):
        seen.append(await client_gone())
        from fastapi import Response
        return Response(status_code=200)

    async def connection_closed():
        return {"type": "http.disconnect"}

    monkeypatch.setattr(app_module, "generate_tile", fake)
    app_module.app.state.mda = local_mda
    await _call_app("/48h/wmts/any/NorthPolarLAEAEurope/0/0/0", connection_closed)
    assert seen == [True]


@pytest.mark.asyncio
async def test_requests_are_logged_with_their_status(monkeypatch, local_mda, caplog):
    import logging

    import sat_wms.app as app_module

    async def never_closes():
        await asyncio.Event().wait()

    app_module.app.state.mda = local_mda
    with caplog.at_level(logging.INFO, logger="sat_wms.access"):
        sent = await _call_app("/48h/wmts/any/NoSuchTileMatrixSet/0/0/0", never_closes)
    assert sent[0]["status"] == 400  # noqa: PLR2004
    assert any("GET" in line and "/48h/wmts/any/NoSuchTileMatrixSet/0/0/0" in line and " 400 " in line
               for line in caplog.messages)
