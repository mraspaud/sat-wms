"""Malformed or extreme requests are answered with a client error, never with a server error."""
import pytest
from fastapi.testclient import TestClient

GETMAP = {"REQUEST": "GetMap", "LAYERS": "overview", "CRS": "EPSG:3575", "BBOX": "0,0,100000,100000",
          "WIDTH": "16", "HEIGHT": "16"}
TILE = "/48h/wmts/overview/NorthPolarLAEAEurope/1/0/0"
BAD_TIMES = ["notatime", "2026-13-45T00:00:00Z", "", "0001-01-01T00:00:00Z"]


@pytest.fixture
def client(local_mda):
    from sat_wms.app import app
    from sat_wms.config import get_supported_crs
    from sat_wms.tms_registry import build_registry
    build_registry(get_supported_crs())
    app.state.mda = local_mda
    return TestClient(app)


@pytest.mark.parametrize("time", BAD_TIMES)
def test_getmap_with_an_unusable_time_is_a_wms_exception_naming_time(client, time):
    res = client.get("/48h/", params=GETMAP | {"TIME": time})
    assert res.status_code == 400
    assert "TIME" in res.text


@pytest.mark.parametrize("time", BAD_TIMES)
def test_gettile_with_an_unusable_time_is_an_ows_exception(client, time):
    res = client.get(TILE, params={"TIME": time})
    assert res.status_code == 400
    assert "InvalidParameterValue" in res.text
    assert "TIME" in res.text


@pytest.mark.parametrize("url", ["/48h/", TILE])
def test_times_with_and_without_a_time_zone_can_be_mixed(client, url):
    params = GETMAP if url == "/48h/" else {}
    res = client.get(url, params=params | {"TIME": "2026-01-01T00:00:00,2026-01-02T00:00:00Z"})
    assert res.status_code == 200


def test_a_time_without_time_zone_is_utc():
    from datetime import datetime, timezone

    from sat_wms.time_utils import parse_end_time
    assert parse_end_time("2026-01-01T12:00:00") == datetime(2026, 1, 1, 12, tzinfo=timezone.utc)


@pytest.mark.parametrize("bbox", ["0,0,1", "0,0,1,1,5", "nan,nan,nan,nan", "-inf,-inf,inf,inf", "a,b,c,d"])
def test_getmap_with_an_unusable_bbox_is_a_wms_exception_naming_bbox(client, bbox):
    res = client.get("/48h/", params=GETMAP | {"BBOX": bbox})
    assert res.status_code == 400
    assert "BBOX" in res.text


@pytest.mark.parametrize("bbox", ["-1e8,-1e8,1e8,1e8", "-40000000,-40000000,40000000,40000000"])
def test_getmap_accepts_a_view_much_wider_than_the_data(client, bbox):
    res = client.get("/48h/", params=GETMAP | {"BBOX": bbox})
    assert res.status_code == 200


@pytest.mark.parametrize("path", ["/", "/wmts", "/wmts/a/NorthPolarLAEAEurope/1/0/0"])
def test_a_duration_too_long_to_represent_is_not_found(client, path):
    res = client.get("/99999999999999d" + path, params={"REQUEST": "GetCapabilities"} if len(path) < 6 else {})  # noqa: PLR2004
    assert res.status_code == 404
