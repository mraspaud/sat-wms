"""The request log tells, for each request, where its time went."""
import logging
import re

import pytest
from fastapi.testclient import TestClient

from tests.test_featureinfo import StubCatalogue

TILE = "/48h/wmts/overview/NorthPolarLAEAEurope/0/0/0"
GETMAP = {"REQUEST": "GetMap", "LAYERS": "overview", "CRS": "EPSG:3575",
          "BBOX": "-1320000,-2781000,569250,245250", "WIDTH": "64", "HEIGHT": "64"}


@pytest.fixture
def client(synth_mda):
    from sat_wms.app import app
    from sat_wms.config import get_supported_crs
    from sat_wms.tms_registry import build_registry
    build_registry(get_supported_crs())
    app.state.mda = synth_mda
    return TestClient(app)


def _logged(caplog, client, url, **kwargs):
    """Make the request and return its line of the request log, as a dict of its ``key=value`` words."""
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="sat_wms.access"):
        response = client.get(url, **kwargs)
    (line,) = [message for message in caplog.messages if message.startswith("GET ")]
    return response, line, dict(word.split("=", 1) for word in line.split() if re.fullmatch(r"[a-z_]+=\S+", word))


def test_a_rendered_tile_tells_its_stages_and_how_many_scenes_it_read(client, caplog):
    response, line, words = _logged(caplog, client, TILE)
    assert response.status_code == 200
    assert f" {response.status_code} " in line
    for stage in ("catalogue", "wait", "read", "encode"):
        assert re.fullmatch(r"\d+ms", words[stage]), line
    assert words["scenes"] == "1"
    assert words["read_scenes"] == "1"


def test_the_stages_come_after_the_total_time(client, caplog):
    _, line, _ = _logged(caplog, client, TILE)
    assert re.search(r" 200 \d+ms catalogue=\d+ms ", line), line


def test_a_tile_says_whether_it_came_from_the_disk_cache(client, caplog, tmp_path):
    from sat_wms.config import config
    with config.set(tile_cache_dir=str(tmp_path)):
        _, _, first = _logged(caplog, client, TILE)
        _, _, second = _logged(caplog, client, TILE)
    assert first["cache"] == "miss"
    assert second["cache"] == "hit"
    assert "read" not in second
    assert "encode" not in second


def test_a_tile_does_not_mention_the_disk_cache_when_there_is_none(client, caplog):
    _, _, words = _logged(caplog, client, TILE)
    assert "cache" not in words


def test_a_tile_without_scenes_says_so(caplog, local_mda):
    from sat_wms.app import app
    app.state.mda = local_mda
    _, _, words = _logged(caplog, TestClient(app), TILE, params={"TIME": "2099-01-01T00:00:00Z"})
    assert words["scenes"] == "0"
    assert "read" not in words


def test_a_map_tells_its_stages_and_how_many_scenes_it_read(client, caplog):
    response, line, words = _logged(caplog, client, "/48h/", params=GETMAP)
    assert response.status_code == 200
    for stage in ("catalogue", "wait", "read", "encode"):
        assert re.fullmatch(r"\d+ms", words[stage]), line
    assert words["scenes"] == "1"
    assert words["read_scenes"] == "1"


def test_feature_info_tells_the_time_of_its_catalogue_query(caplog):
    from sat_wms.app import app
    app.state.mda = StubCatalogue()
    _, line, words = _logged(caplog, TestClient(app), f"{TILE}/0/0.json")
    assert re.fullmatch(r"\d+ms", words["catalogue"]), line


def test_a_request_that_does_no_work_has_only_its_total_time(client, caplog):
    _, line, words = _logged(caplog, client, "/48h/", params={"REQUEST": "Nonsense"})
    assert re.search(r" 400 \d+ms$", line), line
    assert words == {}


def test_the_address_of_the_client_is_not_in_the_request_log(client, caplog):
    _, line, _ = _logged(caplog, client, TILE)
    assert "testclient" not in line
