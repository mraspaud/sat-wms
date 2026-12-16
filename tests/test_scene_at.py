"""Tests for looking up the scene shown at a point, in the CSV and PostGIS catalogues."""
from datetime import datetime, timezone

import pytest
from shapely.geometry import box

from sat_wms.local_mda import LocalMetadataRepository
from sat_wms.pg_mda import PooledMetadataRepository
from tests.test_pg_mda import _make_pool

WHOLE_DAY = (datetime(2026, 12, 9, tzinfo=timezone.utc), datetime(2026, 12, 10, tzinfo=timezone.utc))


def _granule(hour, bounds=(0.0, 0.0, 100_000.0, 100_000.0), product_name="sar-ice", srid=3575, day=9):
    return {
        "product_name": product_name,
        "time": datetime(2026, 12, day, hour, tzinfo=timezone.utc),
        "srid": srid,
        "geom": box(*bounds),
        "filename": f"/data/{day}-{hour}.tiff",
    }


def _local(*granules):
    mda = LocalMetadataRepository()
    mda.granules.extend(granules)
    return mda


@pytest.mark.asyncio
async def test_csv_scene_at_a_point_is_the_newest_one_covering_it():
    mda = _local(_granule(10), _granule(16), _granule(18, bounds=(500_000.0, 0.0, 600_000.0, 100_000.0)))
    scene = await mda.get_scene_at("sar-ice", 50_000.0, 50_000.0, *WHOLE_DAY)
    assert scene == {"time": datetime(2026, 12, 9, 16, tzinfo=timezone.utc)}


@pytest.mark.asyncio
async def test_csv_scene_at_a_point_is_none_outside_the_scenes_the_window_and_the_layer():
    mda = _local(_granule(10), _granule(12, day=8), _granule(14, product_name="other", bounds=(1e6, 0, 2e6, 1e5)))
    assert await mda.get_scene_at("sar-ice", 900_000.0, 50_000.0, *WHOLE_DAY) is None
    assert await mda.get_scene_at("sar-ice", 1_500_000.0, 50_000.0, *WHOLE_DAY) is None
    scene = await mda.get_scene_at("sar-ice", 50_000.0, 50_000.0, *WHOLE_DAY)
    assert scene["time"].hour == 10


@pytest.mark.asyncio
async def test_csv_scene_at_a_point_given_in_another_crs():
    mda = _local(_granule(10, bounds=(-100_000.0, -2_100_000.0, 100_000.0, -1_900_000.0)))
    # 10 E, 72 N is about (0, -2 000 000) in EPSG:3575.
    assert await mda.get_scene_at("sar-ice", 10.0, 72.0, *WHOLE_DAY, src_srid=4326) is not None
    assert await mda.get_scene_at("sar-ice", 60.0, 72.0, *WHOLE_DAY, src_srid=4326) is None


@pytest.mark.asyncio
async def test_postgis_scene_at_a_point_asks_for_the_newest_scene_covering_it():
    pool, cur = _make_pool([])
    cur.fetchone.return_value = {"time": datetime(2026, 12, 9, 16)}
    mda = PooledMetadataRepository(pool)
    scene = await mda.get_scene_at("sar-ice", 10.0, 72.0, *WHOLE_DAY, src_srid=4326)
    assert scene == {"time": datetime(2026, 12, 9, 16)}
    sql, params = cur.execute.call_args.args
    assert "ST_Intersects" in sql
    assert "ORDER BY time DESC" in sql
    assert "LIMIT 1" in sql
    assert params == {"layer_name": "sar-ice", "x": 10.0, "y": 72.0, "srid": 4326,
                      "start_dt": WHOLE_DAY[0], "end_dt": WHOLE_DAY[1]}


@pytest.mark.asyncio
async def test_postgis_scene_at_a_point_is_none_without_a_match():
    pool, _cur = _make_pool([])
    mda = PooledMetadataRepository(pool)
    assert await mda.get_scene_at("sar-ice", 0.0, 0.0, *WHOLE_DAY) is None


@pytest.mark.asyncio
async def test_postgis_is_not_asked_about_a_point_that_is_not_finite():
    pool, cur = _make_pool([])
    mda = PooledMetadataRepository(pool)
    assert await mda.get_scene_at("sar-ice", float("inf"), 0.0, *WHOLE_DAY) is None
    cur.execute.assert_not_called()
