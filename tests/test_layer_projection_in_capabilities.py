"""The capabilities place a layer from the projection its catalogue says its bounding box is in."""
from datetime import datetime, timezone
from xml.etree import ElementTree

import pytest
from fastapi.testclient import TestClient

WMTS = {"wmts": "http://www.opengis.net/wmts/1.0", "ows": "http://www.opengis.net/ows/1.1"}
WMS = {"wms": "http://www.opengis.net/wms"}


class SouthernCatalogue:
    """A catalogue with one layer around 45°E, 75°S, its bounding box in EPSG:3031."""

    async def get_layers(self):
        """Summarise the layer."""
        day = datetime(2026, 12, 9, 16, tzinfo=timezone.utc)
        return [{"layer_name": "south-ice", "start_time": day, "end_time": day,
                 "bbox": "BOX(1000000.0 1000000.0, 1400000.0 1400000.0)", "bbox_crs": "EPSG:3031"}]


@pytest.fixture
def client():
    from sat_wms.app import app
    from sat_wms.config import get_supported_crs
    from sat_wms.tms_registry import build_registry
    build_registry(get_supported_crs())
    app.state.mda = SouthernCatalogue()
    return TestClient(app)


def test_wmts_gives_the_longitudes_and_latitudes_of_the_layer(client):
    document = ElementTree.fromstring(client.get("/48h/wmts?REQUEST=GetCapabilities").text)  # noqa: S314 - our own
    box = document.find("wmts:Contents/wmts:Layer/ows:WGS84BoundingBox", WMTS)
    lon_min, lat_min = map(float, box.find("ows:LowerCorner", WMTS).text.split())
    lon_max, lat_max = map(float, box.find("ows:UpperCorner", WMTS).text.split())
    assert -80 < lat_min <= lat_max < -70
    assert 40 < lon_min <= lon_max < 50


def test_wms_names_the_projection_of_the_bounding_box(client):
    document = ElementTree.fromstring(client.get("/48h/?REQUEST=GetCapabilities").text)  # noqa: S314 - our own
    box = document.find(".//wms:Layer/wms:Layer/wms:BoundingBox", WMS)
    assert box.get("CRS") == "EPSG:3031"
    assert float(box.get("minx")) == 1_000_000.0  # noqa: PLR2004
