"""The credit a data provider asks for is shown with the scenes of its satellites and with the layers."""
from datetime import datetime, timezone
from xml.etree import ElementTree

import pytest
from fastapi.testclient import TestClient

from sat_wms.config import config

WMTS = {"wmts": "http://www.opengis.net/wmts/1.0", "ows": "http://www.opengis.net/ows/1.1"}
WMS = {"wms": "http://www.opengis.net/wms"}
POINT = {"REQUEST": "GetFeatureInfo", "LAYERS": "sar-ice", "QUERY_LAYERS": "sar-ice", "CRS": "EPSG:3575",
         "BBOX": "0,0,100000,200000", "WIDTH": "100", "HEIGHT": "200", "I": "10", "J": "20",
         "INFO_FORMAT": "application/json", "TIME": "2026-12-09T18:00:00Z"}
CREDITS = {"RS02": "RADARSAT-2 Data & Products © MDA ({year})", "Sentinel-1*": "Copernicus Sentinel data ({year})"}


class Catalogue:
    """A catalogue with one layer, recorded from late 2025 to late 2026, and one scene everywhere."""

    def __init__(self, platform_name="RS02"):
        """Start with a scene of the platform (None: the catalogue does not record platforms)."""
        self.scene = {"time": datetime(2026, 12, 9, 16, 14, 17)}
        if platform_name is not None:
            self.scene["platform_name"] = platform_name

    async def get_layers(self):
        """Summarise the layer."""
        return [{"layer_name": "sar-ice", "start_time": datetime(2025, 11, 2, tzinfo=timezone.utc),
                 "end_time": datetime(2026, 12, 9, 16, tzinfo=timezone.utc), "bbox": "BOX(0 0, 100000 200000)"}]

    async def get_scene_at(self, layer_name, x, y, start_dt, end_dt, src_srid=3575):
        """Answer with the scene."""
        return self.scene


def _client(catalogue=None):
    from sat_wms.app import app
    from sat_wms.config import get_supported_crs
    from sat_wms.tms_registry import build_registry
    build_registry(get_supported_crs())
    app.state.mda = catalogue or Catalogue()
    return TestClient(app)


def _properties(client, **params):
    (feature,) = client.get("/48h/", params=POINT | params).json()["features"]
    return feature["properties"]


def test_a_scene_is_described_with_the_credit_of_its_platform_and_its_year_of_acquisition():
    with config.set(credits=CREDITS):
        assert _properties(_client())["credit"] == "RADARSAT-2 Data & Products © MDA (2026)"


def test_a_credit_can_be_given_for_a_family_of_platforms():
    with config.set(credits=CREDITS):
        assert _properties(_client(Catalogue("Sentinel-1D")))["credit"] == "Copernicus Sentinel data (2026)"


def test_the_name_of_a_platform_wins_over_a_pattern_that_also_matches_it():
    with config.set(credits={"*": "Everyone else ({year})", "RS02": "MDA ({year})"}):
        assert _properties(_client())["credit"] == "MDA (2026)"
        assert _properties(_client(Catalogue("PAZ-1")))["credit"] == "Everyone else (2026)"


def test_a_scene_of_a_catalogue_that_records_no_platform_gets_the_credit_given_for_all():
    with config.set(credits={"RS02": "MDA ({year})", "*": "SMHI ({year})"}):
        assert _properties(_client(Catalogue(None)))["credit"] == "SMHI (2026)"


def test_no_credit_is_told_when_none_fits_or_none_is_configured():
    assert "credit" not in _properties(_client())
    with config.set(credits=CREDITS):
        assert "credit" not in _properties(_client(Catalogue("PAZ-1")))
    with config.set(credits={"RS02": ""}):
        assert "credit" not in _properties(_client())


def test_the_credit_is_shown_in_the_html_and_text_descriptions_and_for_a_tile():
    with config.set(credits=CREDITS):
        client = _client()
        assert "RADARSAT-2 Data &amp; Products © MDA (2026)" in client.get(
            "/48h/", params=POINT | {"INFO_FORMAT": "text/html"}).text
        assert "credit: RADARSAT-2 Data & Products © MDA (2026)\n" in client.get(
            "/48h/", params=POINT | {"INFO_FORMAT": "text/plain"}).text
        tile = client.get("/48h/wmts", params={
            "SERVICE": "WMTS", "REQUEST": "GetFeatureInfo", "LAYER": "sar-ice", "INFOFORMAT": "application/json",
            "TILEMATRIXSET": "NorthPolarLAEAEurope", "TILEMATRIX": "3", "TILEROW": "3", "TILECOL": "3",
            "I": "10", "J": "20", "TIME": "2026-12-09T18:00:00Z"})
        assert tile.json()["features"][0]["properties"]["credit"] == "RADARSAT-2 Data & Products © MDA (2026)"


def _wms_layer(client):
    document = ElementTree.fromstring(client.get("/48h/?SERVICE=WMS&REQUEST=GetCapabilities").text)  # noqa: S314
    return document.find("wms:Capability/wms:Layer/wms:Layer", WMS)


def _wmts(client):
    return ElementTree.fromstring(client.get("/48h/wmts?REQUEST=GetCapabilities").text)  # noqa: S314 - our own


def test_wms_layers_are_attributed_with_every_credit_for_the_years_they_span():
    with config.set(credits=CREDITS):
        layer = _wms_layer(_client())
    assert layer.find("wms:Attribution/wms:Title", WMS).text == (
        "RADARSAT-2 Data & Products © MDA (2025-2026) | Copernicus Sentinel data (2025-2026)")
    children = [child.tag.split("}")[1] for child in layer]
    assert children.index("Attribution") == children.index("Dimension") + 1


def test_wmts_layers_and_the_service_tell_the_credits():
    with config.set(credits=CREDITS):
        document = _wmts(_client())
    expected = "RADARSAT-2 Data & Products © MDA (2025-2026) | Copernicus Sentinel data (2025-2026)"
    assert document.find("wmts:Contents/wmts:Layer/ows:Abstract", WMTS).text == expected
    assert document.find("ows:ServiceIdentification/ows:AccessConstraints", WMTS).text == expected
    service = [child.tag.split("}")[1] for child in document.find("ows:ServiceIdentification", WMTS)]
    assert service == ["Title", "ServiceType", "ServiceTypeVersion", "AccessConstraints"]
    layer = [child.tag.split("}")[1] for child in document.find("wmts:Contents/wmts:Layer", WMTS)]
    assert layer[:3] == ["Title", "Abstract", "Identifier"]


def test_a_layer_of_a_single_year_is_credited_for_that_year():
    catalogue = Catalogue()

    async def one_year():
        day = datetime(2026, 12, 9, 16, tzinfo=timezone.utc)
        return [{"layer_name": "sar-ice", "start_time": day, "end_time": day, "bbox": "BOX(0 0, 100000 200000)"}]

    catalogue.get_layers = one_year
    with config.set(credits={"RS02": "MDA ({year})"}):
        assert _wms_layer(_client(catalogue)).find("wms:Attribution/wms:Title", WMS).text == "MDA (2026)"


def test_capabilities_tell_no_credit_when_none_is_configured():
    client = _client()
    assert _wms_layer(client).find("wms:Attribution", WMS) is None
    document = _wmts(client)
    assert document.find("wmts:Contents/wmts:Layer/ows:Abstract", WMTS) is None
    assert document.find("ows:ServiceIdentification/ows:AccessConstraints", WMTS) is None


@pytest.mark.parametrize("configured", ['{"RS02": "MDA ({year})"}', {"RS02": "MDA {year} {unknown} {"}])
def test_credits_given_as_text_or_with_other_braces_do_not_break_the_answer(configured):
    with config.set(credits=configured):
        assert _properties(_client())["credit"].startswith("MDA")
