"""Tests for serving from a MongoDB catalogue."""
from datetime import datetime

from fastapi.testclient import TestClient

from sat_wms.config import config
from sat_wms.mongo_mda import MongoMetadataRepository


def _record(mongodb_url, database, collection, document):
    from pymongo import MongoClient
    with MongoClient(mongodb_url) as client:
        client[database][collection].insert_one(document)


def _forget(mongodb_url, database):
    from pymongo import MongoClient
    with MongoClient(mongodb_url) as client:
        client.drop_database(database)


def test_a_mongodb_url_selects_the_mongodb_repository(mongodb_url):
    from sat_wms.app import app
    with config.set({"database_url": f"{mongodb_url}/sat_wms_app_test"}):
        with TestClient(app):
            assert isinstance(app.state.mda, MongoMetadataRepository)


def test_capabilities_list_the_layers_recorded_in_the_configured_collection(mongodb_url):
    from sat_wms.app import app
    database = "sat_wms_app_test"
    _record(mongodb_url, database, "recorded_files", {
        "uri": "/data/scene.tiff",
        "productname": "sar-ice-log",
        "start_time": datetime(2026, 12, 9, 16, 14, 17),
        "footprint": {"crs": "EPSG:3575", "minx": 0.0, "miny": 0.0, "maxx": 1000.0, "maxy": 1000.0,
                      "geometry": "POLYGON((0 0, 0 1000, 1000 1000, 1000 0, 0 0))"},
    })
    try:
        with config.set({"database_url": f"{mongodb_url}/{database}", "mongodb_collection": "recorded_files"}):
            with TestClient(app) as client:
                response = client.get("/48h/", params={"SERVICE": "WMS", "REQUEST": "GetCapabilities"})
        assert response.status_code == 200
        assert "<Name>sar-ice-log</Name>" in response.text
    finally:
        _forget(mongodb_url, database)


def test_getmap_renders_a_file_recorded_in_mongodb(mongodb_url, test_tif):
    """End to end: the recorded file covering the request is read and rendered (not an empty image)."""
    from rasterio.io import MemoryFile

    from sat_wms.app import app
    database = "sat_wms_app_test"
    _record(mongodb_url, database, "products", {
        "uri": f"ssh://some.host{test_tif}",
        "productname": "sar-ice-log",
        "start_time": datetime(2026, 12, 9, 16, 14, 17),
        "footprint": {"crs": "EPSG:3575", "minx": -1320000.0, "miny": -2781000.0, "maxx": 569250.0,
                      "maxy": 245250.0,
                      "geometry": "POLYGON((-1320000 -2781000, -1320000 245250, 569250 245250, "
                                  "569250 -2781000, -1320000 -2781000))"},
    })
    try:
        with config.set({"database_url": f"{mongodb_url}/{database}"}):
            with TestClient(app) as client:
                response = client.get("/48h/", params={
                    "SERVICE": "WMS", "VERSION": "1.3.0", "REQUEST": "GetMap", "LAYERS": "sar-ice-log",
                    "CRS": "EPSG:3575", "BBOX": "-1320000,-2781000,569250,245250", "WIDTH": "64", "HEIGHT": "64",
                    "FORMAT": "image/png", "TIME": "2026-12-09T17:00:00Z",
                })
        assert response.status_code == 200
        with MemoryFile(response.content) as png, png.open() as image:
            pixels = image.read()
        assert pixels[0, 32, 32] == 128
        assert pixels[-1, 32, 32] == 255
    finally:
        _forget(mongodb_url, database)


def test_only_the_configured_sensor_and_products_are_served(mongodb_url):
    from sat_wms.app import app
    database = "sat_wms_app_selection_test"
    footprint = {"crs": "EPSG:3575", "minx": 0.0, "miny": 0.0, "maxx": 1e5, "maxy": 1e5,
                 "geometry": "POLYGON ((0 0, 100000 0, 100000 100000, 0 100000, 0 0))"}
    for productname, sensor in (("sar-ice", "sar"), ("HH", "sar"), ("VV", "sar"), ("sar-ice", "viirs"),
                                ("overview", "viirs")):
        _record(mongodb_url, database, "files", {
            "uri": f"/data/{sensor}-{productname}.tiff", "productname": productname, "sensor": sensor,
            "start_time": datetime(2026, 12, 9, 16, 14, 17), "footprint": footprint})
    try:
        with config.set({"database_url": f"{mongodb_url}/{database}", "mongodb_collection": "files",
                         "sensor": "sar", "products": "sar-ice, HH"}):
            with TestClient(app) as client:
                capabilities = client.get("/48h/", params={"SERVICE": "WMS", "REQUEST": "GetCapabilities"}).text
    finally:
        _forget(mongodb_url, database)
    assert "<Name>sar-ice</Name>" in capabilities
    assert "<Name>HH</Name>" in capabilities
    assert "<Name>VV</Name>" not in capabilities
    assert "<Name>overview</Name>" not in capabilities
