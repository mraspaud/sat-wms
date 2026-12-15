"""The server only opens catalogue entries that lie under the configured data directories."""
import os

import pytest
from fastapi.testclient import TestClient

from sat_wms.config import config

BBOX = (-1320000.0, -2781000.0, 569250.0, 245250.0)
GETMAP = {"REQUEST": "GetMap", "LAYERS": "any", "CRS": "EPSG:3575", "BBOX": ",".join(map(str, BBOX)),
          "WIDTH": "16", "HEIGHT": "16"}
TILE = "/48h/wmts/any/NorthPolarLAEAEurope/0/0/0"


class _OneFileMDA:
    def __init__(self, path):
        self.path = path

    async def get_latest_time(self, layer_name):
        return None

    async def get_map_assets(self, *args, **kwargs):
        return [{"filename": self.path, "bbox": BBOX, "bbox_srid": 3575}]


def _client(path):
    from sat_wms.app import app
    from sat_wms.config import get_supported_crs
    from sat_wms.tms_registry import build_registry
    build_registry(get_supported_crs())
    app.state.mda = _OneFileMDA(path)
    return TestClient(app)


def _has_data(response):
    assert response.status_code == 200
    from rasterio.io import MemoryFile
    with MemoryFile(response.content) as memfile, memfile.open() as image:
        return bool(image.read().any())


@pytest.mark.parametrize(("url", "params"), [("/48h/", GETMAP), (TILE, {})])
def test_a_file_under_a_data_root_is_served(test_tif, url, params):
    with config.set(data_roots=[os.path.dirname(test_tif)]):
        assert _has_data(_client(test_tif).get(url, params=params))


@pytest.mark.parametrize(("url", "params"), [("/48h/", GETMAP), (TILE, {})])
def test_a_file_outside_the_data_roots_is_not_opened(test_tif, tmp_path_factory, url, params):
    with config.set(data_roots=[str(tmp_path_factory.mktemp("elsewhere"))]):
        assert not _has_data(_client(test_tif).get(url, params=params))


@pytest.mark.parametrize(("url", "params"), [("/48h/", GETMAP), (TILE, {})])
def test_any_file_is_served_when_no_data_root_is_configured(test_tif, url, params):
    assert _has_data(_client(test_tif).get(url, params=params))


def test_a_link_out_of_the_data_roots_is_not_followed(test_tif, tmp_path_factory):
    root = tmp_path_factory.mktemp("root")
    link = root / "link.tif"
    link.symlink_to(test_tif)
    with config.set(data_roots=[str(root)]):
        assert not _has_data(_client(str(link)).get("/48h/", params=GETMAP))


@pytest.mark.parametrize("filename", [
    "https://example.com/scene.tif",
    "/vsicurl/https://example.com/scene.tif",
    "s3://bucket/scene.tif",
    "{root}/../outside.tif",
    "{root}-sibling/scene.tif",
])
def test_remote_and_escaping_names_are_outside_the_data_roots(tmp_path, filename):
    from sat_wms.rendering import allowed_assets
    with config.set(data_roots=str(tmp_path)):
        assert allowed_assets([{"filename": filename.format(root=tmp_path)}]) == []
