"""Request input and catalogue values must never end up as markup in the XML responses."""
from datetime import datetime
from xml.etree import ElementTree

import pytest
from fastapi.testclient import TestClient

MARKUP = '"><script xmlns="http://www.w3.org/1999/xhtml">alert(1)</script>'


class _HostileLayerMDA:
    """Catalogue with a layer name that contains markup."""

    async def get_layers(self):
        return [{"layer_name": MARKUP, "start_time": datetime(2026, 12, 1), "end_time": datetime(2026, 12, 2),
                 "bbox": "BOX(0 0,1 1)"}]


@pytest.fixture
def client():
    from sat_wms.app import app
    app.state.mda = _HostileLayerMDA()
    return TestClient(app)


def _assert_well_formed_without_script(text):
    ElementTree.fromstring(text)  # noqa: S314 - our own response
    assert "<script" not in text


@pytest.mark.parametrize("url", ["/48h/?REQUEST=GetCapabilities", "/48h/wmts?REQUEST=GetCapabilities"])
def test_layer_names_are_escaped_in_capabilities(client, url):
    res = client.get(url)
    assert res.status_code == 200
    _assert_well_formed_without_script(res.text)
    assert "&lt;script" in res.text


@pytest.mark.parametrize("path", ["/{}/", "/{}/wmts"])
def test_the_url_prefix_is_escaped_in_capabilities(client, path):
    res = client.get(path.format("%22%3E%3Cscript%3E"), params={"REQUEST": "GetCapabilities"})
    _assert_well_formed_without_script(res.text)


def test_version_is_escaped_in_the_wms_exception(client):
    res = client.get("/48h/", params={"VERSION": MARKUP})
    assert res.status_code == 400
    _assert_well_formed_without_script(res.text)


def test_crs_is_escaped_in_the_wms_exception(client):
    res = client.get("/48h/", params={"REQUEST": "GetMap", "LAYERS": "a", "CRS": "<script>:1", "BBOX": "0,0,1,1",
                                      "WIDTH": "1", "HEIGHT": "1"})
    assert res.status_code == 400
    _assert_well_formed_without_script(res.text)


def test_tile_matrix_set_is_escaped_in_the_wmts_exception(client):
    res = client.get("/48h/wmts/a/%3Cscript%3E/1/1/1")
    assert res.status_code == 400
    _assert_well_formed_without_script(res.text)
