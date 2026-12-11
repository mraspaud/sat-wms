"""Tests for the MongoDB-backed metadata repository."""
from datetime import datetime

import pytest

from sat_wms.mongo_mda import MongoMetadataRepository


def _box_wkt(minx, miny, maxx, maxy):
    return f"POLYGON(({minx} {miny}, {minx} {maxy}, {maxx} {maxy}, {maxx} {miny}, {minx} {miny}))"


def make_document(uri="/data/scene.tiff", productname="sar-ice-log", start_time=datetime(2026, 12, 9, 16, 14, 17),
                  bounds=(0.0, 0.0, 100_000.0, 100_000.0), geometry=None, crs="EPSG:3575"):
    """Build a document the way a recorded trollflow2 message looks."""
    minx, miny, maxx, maxy = bounds
    return {
        "uri": uri,
        "productname": productname,
        "start_time": start_time,
        "platform_name": "RS02",
        "footprint": {
            "crs": crs,
            "minx": minx, "miny": miny, "maxx": maxx, "maxy": maxy,
            "geometry": geometry or _box_wkt(minx, miny, maxx, maxy),
        },
    }


@pytest.mark.asyncio
async def test_latest_time_is_none_for_unknown_layer(products):
    mda = MongoMetadataRepository(products)
    assert await mda.get_latest_time("sar-ice-log") is None


@pytest.mark.asyncio
async def test_latest_time_is_the_newest_start_time_of_the_layer(products):
    await products.insert_many([
        make_document(uri="/data/a.tiff", start_time=datetime(2026, 12, 9, 16, 0)),
        make_document(uri="/data/b.tiff", start_time=datetime(2026, 12, 9, 18, 0)),
        make_document(uri="/data/c.tiff", start_time=datetime(2026, 12, 9, 20, 0), productname="other"),
    ])
    mda = MongoMetadataRepository(products)
    assert await mda.get_latest_time("sar-ice-log") == datetime(2026, 12, 9, 18, 0)


@pytest.mark.asyncio
async def test_layers_are_empty_for_an_empty_collection(products):
    mda = MongoMetadataRepository(products)
    assert await mda.get_layers() == []


@pytest.mark.asyncio
async def test_layers_summarise_time_range_and_extent_per_product(products):
    await products.insert_many([
        make_document(uri="/data/a.tiff", start_time=datetime(2026, 12, 9, 16, 0), bounds=(0, 10, 100, 200)),
        make_document(uri="/data/b.tiff", start_time=datetime(2026, 12, 9, 18, 0), bounds=(-50, 20, 80, 300)),
        make_document(uri="/data/c.tiff", start_time=datetime(2026, 12, 9, 20, 0), bounds=(1, 2, 3, 4),
                      productname="other"),
    ])
    mda = MongoMetadataRepository(products)
    layers = {layer["layer_name"]: layer for layer in await mda.get_layers()}
    assert set(layers) == {"sar-ice-log", "other"}
    sar = layers["sar-ice-log"]
    assert sar["start_time"] == datetime(2026, 12, 9, 16, 0)
    assert sar["end_time"] == datetime(2026, 12, 9, 18, 0)
    assert sar["bbox"] == "BOX(-50.0 10.0, 100.0 300.0)"


@pytest.mark.asyncio
async def test_layers_ignore_documents_with_a_footprint_in_another_crs(products):
    await products.insert_many([
        make_document(uri="/data/a.tiff", bounds=(0, 10, 100, 200)),
        make_document(uri="/data/b.tiff", bounds=(-9e6, -9e6, 9e6, 9e6), crs="EPSG:3031"),
        {"uri": "/data/no-footprint.tiff", "productname": "sar-ice-log", "start_time": datetime(2026, 12, 9)},
    ])
    mda = MongoMetadataRepository(products)
    (layer,) = await mda.get_layers()
    assert layer["bbox"] == "BOX(0.0 10.0, 100.0 200.0)"


