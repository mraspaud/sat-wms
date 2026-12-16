"""GetFeatureInfo tells which scene of the mosaic is shown at a point of a map."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

REQUEST = {"REQUEST": "GetFeatureInfo", "LAYERS": "sar-ice", "QUERY_LAYERS": "sar-ice", "CRS": "EPSG:3575",
           "BBOX": "0,0,100000,200000", "WIDTH": "100", "HEIGHT": "200", "I": "10", "J": "20",
           "INFO_FORMAT": "application/json", "TIME": "2026-12-09T18:00:00Z"}
SCENE = {"time": datetime(2026, 12, 9, 16, 14, 17), "platform_name": "RS02", "instrument_mode": "ScanSAR Wide"}


class StubCatalogue:
    """A catalogue that has one scene everywhere, or none, and remembers what it was asked."""

    def __init__(self, scene=SCENE):
        """Start with one scene and nothing asked."""
        self.scene = scene
        self.asked = []

    async def get_scene_at(self, layer_name, x, y, start_dt, end_dt, src_srid=3575):
        """Remember the question and answer with the scene."""
        self.asked.append({"layer_name": layer_name, "x": x, "y": y, "start_dt": start_dt, "end_dt": end_dt,
                           "src_srid": src_srid})
        return self.scene


@pytest.fixture
def catalogue():
    return StubCatalogue()


@pytest.fixture
def client(catalogue):
    from sat_wms.app import app
    app.state.mda = catalogue
    return TestClient(app)


def test_the_scene_at_the_point_is_described_as_json(client):
    res = client.get("/48h/", params=REQUEST)
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("application/json")
    (feature,) = res.json()["features"]
    assert feature["properties"] == {"layer": "sar-ice", "time": "2026-12-09T16:14:17Z", "platform_name": "RS02",
                                     "instrument_mode": "ScanSAR Wide"}


def test_the_catalogue_is_asked_about_the_centre_of_the_pixel(client, catalogue):
    client.get("/48h/", params=REQUEST)
    (asked,) = catalogue.asked
    assert asked["layer_name"] == "sar-ice"
    assert asked["x"] == pytest.approx(10_500.0)
    assert asked["y"] == pytest.approx(179_500.0)
    assert asked["src_srid"] == 3575


def test_the_catalogue_is_asked_about_the_time_window_of_the_map(client, catalogue):
    client.get("/48h/", params=REQUEST)
    (asked,) = catalogue.asked
    end = datetime(2026, 12, 9, 18, tzinfo=timezone.utc)
    assert asked["end_dt"] == end
    assert asked["start_dt"] == end - timedelta(hours=48)


def test_the_point_of_the_feature_is_where_the_user_clicked(client):
    feature = client.get("/48h/", params=REQUEST).json()["features"][0]
    assert feature["geometry"] == {"type": "Point", "coordinates": [pytest.approx(10_500.0), pytest.approx(179_500.0)]}


def test_latitude_comes_first_in_the_bbox_of_a_geographic_crs(client, catalogue):
    client.get("/48h/", params=REQUEST | {"CRS": "EPSG:4326", "BBOX": "60,10,70,30", "WIDTH": "200",
                                          "HEIGHT": "100", "I": "0", "J": "0"})
    (asked,) = catalogue.asked
    assert asked["x"] == pytest.approx(10.05)
    assert asked["y"] == pytest.approx(69.95)
    assert asked["src_srid"] == 4326


def test_no_scene_at_the_point_is_an_empty_collection(client, catalogue):
    catalogue.scene = None
    res = client.get("/48h/", params=REQUEST)
    assert res.status_code == 200
    assert res.json()["features"] == []


def test_the_scene_can_be_described_as_html(client):
    res = client.get("/48h/", params=REQUEST | {"INFO_FORMAT": "text/html"})
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("text/html")
    assert "2026-12-09T16:14:17Z" in res.text
    assert "RS02" in res.text
    assert "ScanSAR Wide" in res.text


def test_html_says_so_when_there_is_no_scene(client, catalogue):
    catalogue.scene = None
    res = client.get("/48h/", params=REQUEST | {"INFO_FORMAT": "text/html"})
    assert res.status_code == 200
    assert "No data" in res.text


def test_what_the_catalogue_holds_is_escaped_in_html(client, catalogue):
    catalogue.scene = SCENE | {"platform_name": "<script>alert(1)</script>"}
    res = client.get("/48h/", params=REQUEST | {"INFO_FORMAT": "text/html", "LAYERS": "<b>x", "QUERY_LAYERS": "<b>x"})
    assert "<script>" not in res.text
    assert "<b>x" not in res.text


def test_the_scene_can_be_described_as_plain_text(client):
    res = client.get("/48h/", params=REQUEST | {"INFO_FORMAT": "text/plain"})
    assert res.headers["content-type"].startswith("text/plain")
    assert "time: 2026-12-09T16:14:17Z" in res.text.splitlines()
    assert "platform_name: RS02" in res.text.splitlines()


def test_json_is_the_format_when_none_is_asked_for(client):
    params = dict(REQUEST)
    del params["INFO_FORMAT"]
    assert client.get("/48h/", params=params).headers["content-type"].startswith("application/json")


def test_query_layers_may_be_left_out(client, catalogue):
    params = dict(REQUEST)
    del params["QUERY_LAYERS"]
    assert client.get("/48h/", params=params).status_code == 200
    assert catalogue.asked[0]["layer_name"] == "sar-ice"


def test_a_time_with_a_time_zone_is_told_in_utc(client, catalogue):
    catalogue.scene = {"time": datetime(2026, 12, 9, 17, 14, 17, tzinfo=timezone(timedelta(hours=1)))}
    feature = client.get("/48h/", params=REQUEST).json()["features"][0]
    assert feature["properties"]["time"] == "2026-12-09T16:14:17Z"


def test_the_answer_is_not_kept_for_long(client):
    assert client.get("/48h/", params=REQUEST).headers["cache-control"] == "public, max-age=60"


@pytest.mark.parametrize(("change", "code"), [
    ({"I": "100"}, "InvalidPoint"),
    ({"J": "200"}, "InvalidPoint"),
    ({"I": "-1"}, "InvalidPoint"),
    ({"I": "abc"}, "InvalidPoint"),
    ({"J": ""}, "InvalidPoint"),
    ({"INFO_FORMAT": "application/pdf"}, "InvalidFormat"),
    ({"CRS": "EPSG:9999"}, "InvalidCRS"),
])
def test_an_unusable_request_is_a_wms_exception(client, catalogue, change, code):
    res = client.get("/48h/", params=REQUEST | change)
    assert res.status_code == 400
    assert f'code="{code}"' in res.text
    assert catalogue.asked == []


@pytest.mark.parametrize("change", [{"TIME": "notatime"}, {"BBOX": "0,0,1"}, {"WIDTH": "0"}, {"WIDTH": "100000"}])
def test_the_checks_of_getmap_apply(client, catalogue, change):
    res = client.get("/48h/", params=REQUEST | change)
    assert res.status_code == 400
    assert catalogue.asked == []


def test_a_point_must_be_given(client):
    params = dict(REQUEST)
    del params["I"]
    res = client.get("/48h/", params=params)
    assert res.status_code == 400
    assert 'code="InvalidPoint"' in res.text
