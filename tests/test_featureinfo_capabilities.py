"""The capabilities tell clients that the layers can be queried, and how."""
from xml.etree import ElementTree

import pytest
from fastapi.testclient import TestClient

WMTS = {"wmts": "http://www.opengis.net/wmts/1.0", "ows": "http://www.opengis.net/ows/1.1"}
WMS = {"wms": "http://www.opengis.net/wms"}
INFO_FORMATS = ["application/json", "text/html", "text/plain"]


@pytest.fixture
def client(local_mda):
    from sat_wms.app import app
    from sat_wms.config import get_supported_crs
    from sat_wms.tms_registry import build_registry
    build_registry(get_supported_crs())
    app.state.mda = local_mda
    return TestClient(app)


@pytest.fixture
def wmts(client):
    return ElementTree.fromstring(client.get("/48h/wmts?REQUEST=GetCapabilities").text)  # noqa: S314 - our own response


@pytest.fixture
def wms(client):
    return ElementTree.fromstring(client.get("/48h/?REQUEST=GetCapabilities").text)  # noqa: S314 - our own response


def test_wmts_offers_the_getfeatureinfo_operation(wmts):
    names = [operation.get("name") for operation in wmts.findall("ows:OperationsMetadata/ows:Operation", WMTS)]
    assert "GetFeatureInfo" in names


def test_every_wmts_layer_lists_its_info_formats_between_formats_and_dimensions(wmts):
    layers = wmts.findall("wmts:Contents/wmts:Layer", WMTS)
    assert layers
    for layer in layers:
        assert [element.text for element in layer.findall("wmts:InfoFormat", WMTS)] == INFO_FORMATS
        tags = [child.tag.split("}")[1] for child in layer]
        assert tags.index("Format") < tags.index("InfoFormat") < tags.index("Dimension")


def test_every_wmts_layer_has_a_feature_info_address_per_format(wmts, client):
    from sat_wms.config import config
    for layer in wmts.findall("wmts:Contents/wmts:Layer", WMTS):
        name = layer.find("ows:Identifier", WMTS).text
        resources = {resource.get("format"): resource.get("template")
                     for resource in layer.findall("wmts:ResourceURL", WMTS)
                     if resource.get("resourceType") == "FeatureInfo"}
        assert sorted(resources) == sorted(INFO_FORMATS)
        assert resources["application/json"] == (
            f"{config.get('base_url')}/48h/wmts/{name}/{{TileMatrixSet}}/{{TileMatrix}}/{{TileRow}}/{{TileCol}}"
            "/{J}/{I}.json")
        assert resources["text/html"].endswith("/{J}/{I}.html")
        assert resources["text/plain"].endswith("/{J}/{I}.txt")


def test_the_advertised_feature_info_address_works(wmts, client):
    layer = wmts.find("wmts:Contents/wmts:Layer", WMTS)
    template = next(resource.get("template") for resource in layer.findall("wmts:ResourceURL", WMTS)
                    if resource.get("resourceType") == "FeatureInfo" and resource.get("format") == "application/json")
    from sat_wms.config import config
    path = template.removeprefix(config.get("base_url")).format(
        TileMatrixSet="NorthPolarLAEAEurope", TileMatrix=1, TileRow=0, TileCol=0, J=3, I=4)
    res = client.get(path)
    assert res.status_code == 200
    assert res.json()["type"] == "FeatureCollection"


def test_wms_offers_getfeatureinfo_with_its_formats(wms):
    formats = [element.text for element in wms.findall("wms:Capability/wms:Request/wms:GetFeatureInfo/wms:Format", WMS)]
    assert formats == INFO_FORMATS


def test_wms_layers_are_queryable(wms):
    layers = wms.findall("wms:Capability/wms:Layer/wms:Layer", WMS)
    assert layers
    assert all(layer.get("queryable") == "1" for layer in layers)
