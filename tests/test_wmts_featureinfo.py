"""WMTS GetFeatureInfo tells which scene of the mosaic is shown at a pixel of a tile."""
from datetime import datetime, timedelta, timezone

import morecantile
import pytest
from fastapi.testclient import TestClient

from tests.test_featureinfo import StubCatalogue

TMS = "NorthPolarLAEAEurope"
KVP = {"SERVICE": "WMTS", "REQUEST": "GetFeatureInfo", "VERSION": "1.0.0", "LAYER": "sar-ice", "STYLE": "default",
       "FORMAT": "image/png", "TILEMATRIXSET": TMS, "TILEMATRIX": "3", "TILEROW": "2", "TILECOL": "5",
       "I": "0", "J": "0", "INFOFORMAT": "application/json", "TIME": "2026-12-09T18:00:00Z"}
REST = f"/48h/wmts/sar-ice/{TMS}/3/2/5/0/0.json"


@pytest.fixture
def catalogue():
    return StubCatalogue()


@pytest.fixture
def client(catalogue):
    from sat_wms.app import app
    from sat_wms.config import get_supported_crs
    from sat_wms.tms_registry import build_registry
    build_registry(get_supported_crs())
    app.state.mda = catalogue
    return TestClient(app)


def _tile_bounds():
    from sat_wms.tms_registry import get_by_name
    tms = get_by_name(TMS)
    return tms.xy_bounds(morecantile.Tile(5, 2, 3)), tms.matrix(3)


def test_the_scene_at_the_pixel_of_the_tile_is_described_as_json(client):
    res = client.get("/48h/wmts", params=KVP)
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("application/json")
    (feature,) = res.json()["features"]
    assert feature["properties"] == {"layer": "sar-ice", "time": "2026-12-09T16:14:17Z", "platform_name": "RS02",
                                     "instrument_mode": "ScanSAR Wide"}


def test_the_first_pixel_is_at_the_top_left_of_the_tile(client, catalogue):
    client.get("/48h/wmts", params=KVP)
    bounds, matrix = _tile_bounds()
    (asked,) = catalogue.asked
    assert asked["x"] == pytest.approx(bounds.left + 0.5 * (bounds.right - bounds.left) / matrix.tileWidth)
    assert asked["y"] == pytest.approx(bounds.top - 0.5 * (bounds.top - bounds.bottom) / matrix.tileHeight)
    assert asked["src_srid"] == 3575
    assert asked["layer_name"] == "sar-ice"


def test_the_last_pixel_is_at_the_bottom_right_of_the_tile(client, catalogue):
    bounds, matrix = _tile_bounds()
    client.get("/48h/wmts", params=KVP | {"I": str(matrix.tileWidth - 1), "J": str(matrix.tileHeight - 1)})
    (asked,) = catalogue.asked
    assert asked["x"] == pytest.approx(bounds.right - 0.5 * (bounds.right - bounds.left) / matrix.tileWidth)
    assert asked["y"] == pytest.approx(bounds.bottom + 0.5 * (bounds.top - bounds.bottom) / matrix.tileHeight)


def test_the_catalogue_is_asked_about_the_time_window_of_the_tile(client, catalogue):
    client.get("/48h/wmts", params=KVP)
    end = datetime(2026, 12, 9, 18, tzinfo=timezone.utc)
    assert catalogue.asked[0]["end_dt"] == end
    assert catalogue.asked[0]["start_dt"] == end - timedelta(hours=48)


def test_no_scene_at_the_pixel_is_an_empty_collection(client, catalogue):
    catalogue.scene = None
    res = client.get("/48h/wmts", params=KVP)
    assert res.status_code == 200
    assert res.json()["features"] == []


def test_html_can_be_asked_for(client):
    res = client.get("/48h/wmts", params=KVP | {"INFOFORMAT": "text/html"})
    assert res.headers["content-type"].startswith("text/html")
    assert "RS02" in res.text


def test_the_answer_is_not_kept_for_long(client):
    assert client.get("/48h/wmts", params=KVP).headers["cache-control"] == "public, max-age=60"


def test_the_rest_address_gives_the_same_answer_as_the_key_value_one(client, catalogue):
    rest = client.get(REST, params={"TIME": KVP["TIME"]})
    kvp = client.get("/48h/wmts", params=KVP)
    assert rest.status_code == 200
    assert rest.json() == kvp.json()
    assert catalogue.asked[0] == catalogue.asked[1]


@pytest.mark.parametrize(("extension", "media_type"), [("json", "application/json"), ("html", "text/html"),
                                                       ("txt", "text/plain")])
def test_the_extension_of_the_rest_address_chooses_the_format(client, extension, media_type):
    res = client.get(f"/48h/wmts/sar-ice/{TMS}/3/2/5/0/0.{extension}")
    assert res.status_code == 200
    assert res.headers["content-type"].startswith(media_type)


def test_the_rest_address_takes_the_row_of_the_pixel_before_its_column(client, catalogue):
    client.get(f"/48h/wmts/sar-ice/{TMS}/3/2/5/7/0.json")
    client.get(f"/48h/wmts/sar-ice/{TMS}/3/2/5/0/0.json")
    assert catalogue.asked[0]["y"] < catalogue.asked[1]["y"]
    assert catalogue.asked[0]["x"] == catalogue.asked[1]["x"]


@pytest.mark.parametrize(("change", "code"), [
    ({"I": "256"}, "PointIJOutOfRange"),
    ({"J": "-1"}, "PointIJOutOfRange"),
    ({"I": "abc"}, "InvalidParameterValue"),
    ({"INFOFORMAT": "application/pdf"}, "InvalidParameterValue"),
    ({"TILEMATRIXSET": "Nowhere"}, "InvalidParameterValue"),
    ({"TILEMATRIX": "99"}, "TileOutOfRange"),
    ({"TILEROW": "99999"}, "TileOutOfRange"),
    ({"TIME": "notatime"}, "InvalidParameterValue"),
])
def test_an_unusable_request_is_an_ows_exception(client, catalogue, change, code):
    res = client.get("/48h/wmts", params=KVP | change)
    assert res.status_code == 400
    assert f'exceptionCode="{code}"' in res.text
    assert catalogue.asked == []


@pytest.mark.parametrize("missing", ["I", "J", "LAYER", "TILECOL"])
def test_a_missing_parameter_is_a_client_error(client, catalogue, missing):
    params = dict(KVP)
    del params[missing]
    assert client.get("/48h/wmts", params=params).status_code == 400
    assert catalogue.asked == []


@pytest.mark.parametrize("path", [f"/48h/wmts/sar-ice/{TMS}/3/2/5/0/0.pdf", f"/48h/wmts/sar-ice/{TMS}/3/2/5/0/x.json",
                                  f"/48h/wmts/sar-ice/{TMS}/3/2/5/999/0.json"])
def test_an_unusable_rest_address_is_a_client_error(client, catalogue, path):
    assert client.get(path).status_code == 400
    assert catalogue.asked == []


def test_the_time_window_must_be_an_allowed_one(client, catalogue):
    from sat_wms.config import config
    with config.set(allowed_durations=["48h"]):
        assert client.get("/100000d/wmts", params=KVP).status_code == 404
        assert client.get(REST.replace("48h", "100000d")).status_code == 404
    assert catalogue.asked == []
