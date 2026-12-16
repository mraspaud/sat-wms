"""Shared test fixtures."""
import os
import shutil
import socket
import subprocess
import time
import uuid

import numpy as np
import pytest
import pytest_asyncio
import rasterio
from pymongo import AsyncMongoClient, MongoClient
from rasterio.crs import CRS
from rasterio.transform import from_bounds

from sat_wms.local_mda import LocalMetadataRepository


@pytest.fixture
def local_mda():
    """LocalMetadataRepository loaded from the test CSV."""
    return LocalMetadataRepository("data/test_data.csv")


@pytest.fixture
def test_tif(tmp_path):
    """Minimal 10×10 RGBA GeoTIFF in EPSG:3575 covering the first CSV granule bbox."""
    data = np.zeros((4, 10, 10), dtype=np.uint8)
    data[:3, :, :] = 128
    data[3, :, :] = 255
    transform = from_bounds(-1320000, -2781000, 569250, 245250, 10, 10)
    path = tmp_path / "test.tif"
    with rasterio.open(
        path, "w", driver="GTiff",
        height=10, width=10, count=4, dtype=np.uint8,
        crs=CRS.from_epsg(3575), transform=transform,
    ) as dst:
        dst.write(data)
    return str(path)


@pytest.fixture
def synth_mda(test_tif):
    """Stub MDA that always returns the synthetic test GeoTIFF."""
    class SyntheticMDA:
        def __init__(self, path):
            self.path = path

        async def get_latest_time(self, layer_name):
            return None

        async def get_map_assets(self, *args, **kwargs):
            return [{"filename": self.path, "bbox": (-1320000.0, -2781000.0, 569250.0, 245250.0), "bbox_srid": 3575}]

    return SyntheticMDA(test_tif)


# MongoDB fixtures.
# The tests need a MongoDB server. Either point ``SAT_WMS_TEST_MONGODB_URL`` at a
# running one, or have a ``mongod`` executable on the PATH (one is then started in
# a temporary directory). The tests are skipped when neither is available.


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait_until_up(url, timeout=30):
    deadline = time.monotonic() + timeout
    while True:
        try:
            with MongoClient(url, serverSelectionTimeoutMS=500) as client:
                client.admin.command("ping")
            return
        except Exception:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.2)


@pytest.fixture(scope="session")
def mongodb_url(tmp_path_factory):
    """URL of a MongoDB server to test against."""
    url = os.environ.get("SAT_WMS_TEST_MONGODB_URL")
    if url:
        yield url
        return
    mongod = shutil.which("mongod")
    if mongod is None:
        pytest.skip("No MongoDB available: set SAT_WMS_TEST_MONGODB_URL or put mongod on the PATH")
    port = _free_port()
    dbpath = tmp_path_factory.mktemp("mongod")
    proc = subprocess.Popen(  # noqa: S603
        [mongod, "--dbpath", str(dbpath), "--port", str(port), "--bind_ip", "127.0.0.1", "--nounixsocket"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    url = f"mongodb://127.0.0.1:{port}"
    try:
        _wait_until_up(url)
        yield url
    finally:
        proc.terminate()
        proc.wait(timeout=30)


@pytest_asyncio.fixture
async def products(mongodb_url):
    """Empty MongoDB collection, dropped after the test."""
    async with AsyncMongoClient(mongodb_url) as client:
        collection = client["sat_wms_test"][f"products_{uuid.uuid4().hex}"]
        try:
            yield collection
        finally:
            await collection.drop()


# PostGIS fixtures.
# The tests need a PostgreSQL server with the PostGIS extension: point
# ``SAT_WMS_TEST_POSTGIS_URL`` at a database of one. They are skipped otherwise.


@pytest_asyncio.fixture
async def granules():
    """Fill an empty PostGIS table of granules, the one the server reads, dropped after the test.

    The fixture is a function adding a granule: ``await granules(name, time, filename, box, srid)``.
    """
    url = os.environ.get("SAT_WMS_TEST_POSTGIS_URL")
    if not url:
        pytest.skip("No PostGIS available: set SAT_WMS_TEST_POSTGIS_URL")
    from psycopg_pool import AsyncConnectionPool

    from sat_wms.config import config

    table = f"public.granules_{uuid.uuid4().hex}"
    async with AsyncConnectionPool(url, min_size=1, max_size=2) as pool:
        async with pool.connection() as conn:
            await conn.execute("CREATE EXTENSION IF NOT EXISTS postgis")
            await conn.execute(f"CREATE TABLE {table} (product_name text, time timestamp, filename text, "
                               "geom geometry)")

        async def add(product_name, time, filename, box, srid):
            async with pool.connection() as conn:
                await conn.execute(
                    f"INSERT INTO {table} VALUES (%s, %s, %s, ST_SetSRID(ST_MakeEnvelope(%s, %s, %s, %s), %s))",  # noqa: S608
                    (product_name, time, filename, *box, srid))

        add.pool = pool
        try:
            with config.set(products_table_name=table):
                yield add
        finally:
            async with pool.connection() as conn:
                await conn.execute(f"DROP TABLE {table}")
