"""Tests for the MongoDB-backed metadata repository."""
from datetime import datetime, timezone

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
async def test_layers_ignore_older_documents_with_a_footprint_in_another_crs(products):
    await products.insert_many([
        make_document(uri="/data/a.tiff", bounds=(0, 10, 100, 200)),
        make_document(uri="/data/b.tiff", bounds=(-9e6, -9e6, 9e6, 9e6), crs="EPSG:3031",
                      start_time=datetime(2026, 12, 9, 16, 5)),
        {"uri": "/data/no-footprint.tiff", "productname": "sar-ice-log", "start_time": datetime(2026, 12, 9)},
    ])
    mda = MongoMetadataRepository(products)
    (layer,) = await mda.get_layers()
    assert layer["bbox"] == "BOX(0.0 10.0, 100.0 200.0)"




WINDOW = (datetime(2026, 12, 9, 16, 0, tzinfo=timezone.utc), datetime(2026, 12, 9, 17, 0, tzinfo=timezone.utc))
EVERYWHERE = [-4_000_000, -4_000_000, 4_000_000, 4_000_000]


@pytest.mark.asyncio
async def test_map_assets_have_filename_bbox_and_srid(products):
    await products.insert_one(make_document(uri="/data/a.tiff", bounds=(0, 10, 100, 200)))
    mda = MongoMetadataRepository(products)
    assets = await mda.get_map_assets("sar-ice-log", EVERYWHERE, *WINDOW, src_srid=3575)
    assert assets == [{"filename": "/data/a.tiff", "bbox": (0.0, 10.0, 100.0, 200.0), "bbox_srid": 3575}]
    assert all(isinstance(value, float) for value in assets[0]["bbox"])


@pytest.mark.asyncio
async def test_map_assets_are_limited_to_the_layer_and_time_window(products):
    await products.insert_many([
        make_document(uri="/data/before.tiff", start_time=datetime(2026, 12, 9, 15, 59, 59)),
        make_document(uri="/data/start.tiff", start_time=datetime(2026, 12, 9, 16, 0)),
        make_document(uri="/data/end.tiff", start_time=datetime(2026, 12, 9, 17, 0)),
        make_document(uri="/data/after.tiff", start_time=datetime(2026, 12, 9, 17, 0, 1)),
        make_document(uri="/data/other.tiff", start_time=datetime(2026, 12, 9, 16, 30), productname="other"),
    ])
    mda = MongoMetadataRepository(products)
    assets = await mda.get_map_assets("sar-ice-log", EVERYWHERE, *WINDOW)
    assert [asset["filename"] for asset in assets] == ["/data/end.tiff", "/data/start.tiff"]


@pytest.mark.asyncio
async def test_map_assets_are_ordered_newest_first(products):
    await products.insert_many([
        make_document(uri="/data/1.tiff", start_time=datetime(2026, 12, 9, 16, 10)),
        make_document(uri="/data/3.tiff", start_time=datetime(2026, 12, 9, 16, 50)),
        make_document(uri="/data/2.tiff", start_time=datetime(2026, 12, 9, 16, 30)),
    ])
    mda = MongoMetadataRepository(products)
    assets = await mda.get_map_assets("sar-ice-log", EVERYWHERE, *WINDOW)
    assert [asset["filename"] for asset in assets] == ["/data/3.tiff", "/data/2.tiff", "/data/1.tiff"]


@pytest.mark.asyncio
async def test_map_assets_exclude_footprints_outside_the_requested_box(products):
    await products.insert_many([
        make_document(uri="/data/inside.tiff", bounds=(0, 0, 100, 100)),
        make_document(uri="/data/overlapping.tiff", bounds=(90, 90, 300, 300)),
        make_document(uri="/data/right.tiff", bounds=(200, 0, 300, 100)),
        make_document(uri="/data/left.tiff", bounds=(-300, 0, -200, 100)),
        make_document(uri="/data/above.tiff", bounds=(0, 200, 100, 300)),
        make_document(uri="/data/below.tiff", bounds=(0, -300, 100, -200)),
    ])
    mda = MongoMetadataRepository(products)
    assets = await mda.get_map_assets("sar-ice-log", [-10, -10, 110, 110], *WINDOW, src_srid=3575)
    assert {asset["filename"] for asset in assets} == {"/data/inside.tiff", "/data/overlapping.tiff"}


@pytest.mark.asyncio
async def test_map_assets_use_the_footprint_shape_and_not_only_its_bounds(products):
    """A slanted swath has a bounding box much larger than the data."""
    slanted = "POLYGON((0 0, 100 0, 1000 900, 1000 1000, 900 1000, 0 100, 0 0))"
    await products.insert_one(make_document(uri="/data/slanted.tiff", bounds=(0, 0, 1000, 1000), geometry=slanted))
    mda = MongoMetadataRepository(products)
    in_the_empty_corner = [700, 0, 1000, 200]
    on_the_swath = [400, 400, 600, 600]
    assert await mda.get_map_assets("sar-ice-log", in_the_empty_corner, *WINDOW, src_srid=3575) == []
    assert len(await mda.get_map_assets("sar-ice-log", on_the_swath, *WINDOW, src_srid=3575)) == 1


@pytest.mark.asyncio
async def test_map_assets_ignore_documents_without_a_usable_footprint(products):
    await products.insert_many([
        make_document(uri="/data/a.tiff"),
        make_document(uri="/data/south.tiff", crs="EPSG:3031", start_time=datetime(2026, 12, 9, 16, 5)),
        {"uri": "/data/no-footprint.tiff", "productname": "sar-ice-log", "start_time": datetime(2026, 12, 9, 16, 30)},
    ])
    mda = MongoMetadataRepository(products)
    assets = await mda.get_map_assets("sar-ice-log", EVERYWHERE, *WINDOW)
    assert [asset["filename"] for asset in assets] == ["/data/a.tiff"]


# Svalbard, roughly: a box in the footprint CRS (EPSG:3575) and where it is in longitude/latitude.
SVALBARD_3575 = (100_000.0, -1_400_000.0, 400_000.0, -1_100_000.0)


@pytest.mark.asyncio
async def test_map_assets_reproject_a_request_made_in_another_crs(products):
    await products.insert_one(make_document(uri="/data/svalbard.tiff", bounds=SVALBARD_3575))
    mda = MongoMetadataRepository(products)
    over_svalbard = [12.0, 77.5, 22.0, 79.5]
    over_greenland = [-50.0, 70.0, -30.0, 75.0]
    assert len(await mda.get_map_assets("sar-ice-log", over_svalbard, *WINDOW, src_srid=4326)) == 1
    assert await mda.get_map_assets("sar-ice-log", over_greenland, *WINDOW, src_srid=4326) == []


@pytest.mark.asyncio
async def test_map_assets_report_the_bbox_in_the_crs_of_the_request(products):
    await products.insert_one(make_document(uri="/data/svalbard.tiff", bounds=SVALBARD_3575))
    mda = MongoMetadataRepository(products)
    (asset,) = await mda.get_map_assets("sar-ice-log", [12.0, 77.5, 22.0, 79.5], *WINDOW, src_srid=4326)
    assert asset["bbox_srid"] == 4326
    min_lon, min_lat, max_lon, max_lat = asset["bbox"]
    assert 13.0 < min_lon < 15.5
    assert 76.5 < min_lat < 77.5
    assert 25.0 < max_lon < 30.0
    assert 79.5 < max_lat < 80.5


@pytest.mark.asyncio
async def test_map_assets_follow_the_curved_edges_of_a_reprojected_request(products):
    """Around the pole a lon/lat box is a ring sector: its edges must not be cut straight."""
    # Just north of the 70N parallel at 15E: inside the request, but outside the straight chord
    # joining its two southern corners (at 0E and 30E).
    await products.insert_one(
        make_document(uri="/data/arc.tiff", bounds=(185_000, -2_190_000, 200_000, -2_160_000)))
    mda = MongoMetadataRepository(products)
    assets = await mda.get_map_assets("sar-ice-log", [0.0, 70.0, 30.0, 80.0], *WINDOW, src_srid=4326)
    assert len(assets) == 1


@pytest.mark.asyncio
async def test_map_assets_survive_a_request_that_cannot_be_reprojected(products):
    """A whole-world request has no sensible outline in a polar projection: fall back to time filtering."""
    await products.insert_one(make_document(uri="/data/a.tiff", bounds=SVALBARD_3575))
    mda = MongoMetadataRepository(products)
    assets = await mda.get_map_assets("sar-ice-log", [-180.0, -90.0, 180.0, 90.0], *WINDOW, src_srid=4326)
    assert [asset["filename"] for asset in assets] == ["/data/a.tiff"]


@pytest.mark.parametrize(("uri", "filename"), [
    ("/data/scene.tiff", "/data/scene.tiff"),
    ("file:///data/scene.tiff", "/data/scene.tiff"),
    ("ssh://lxserv1863.smhi.se/san1/polar_out/scene.tiff", "/san1/polar_out/scene.tiff"),
    ("s3://bucket/key/scene.tiff", "s3://bucket/key/scene.tiff"),
    ("https://example.com/scene.tiff", "https://example.com/scene.tiff"),
])
@pytest.mark.asyncio
async def test_map_assets_turn_recorded_uris_into_readable_filenames(products, uri, filename):
    """pytroll-db records local files as ssh://host/path, the server reads them from the path."""
    await products.insert_one(make_document(uri=uri))
    mda = MongoMetadataRepository(products)
    (asset,) = await mda.get_map_assets("sar-ice-log", EVERYWHERE, *WINDOW)
    assert asset["filename"] == filename


class _CountingTransformer:
    """Stands in for a pyproj transformer and remembers how many points it was given."""

    def __init__(self):
        self.points = 0

    def transform(self, xs, ys):
        self.points += len(xs)
        return xs, ys


@pytest.mark.parametrize("half_size", [1e8, 1e11, 1e15])
def test_reprojecting_a_box_costs_a_bounded_number_of_points_whatever_its_size(monkeypatch, half_size):
    from sat_wms import mongo_mda

    transformer = _CountingTransformer()
    monkeypatch.setattr(mongo_mda.projections, "transformer", lambda src, dst: transformer)
    mongo_mda._reproject_box([-half_size, -half_size, half_size, half_size], "EPSG:3857", "EPSG:3575")
    assert 0 < transformer.points <= 1100


def test_reprojecting_a_small_box_keeps_the_fine_densification(monkeypatch):
    from sat_wms import mongo_mda

    transformer = _CountingTransformer()
    monkeypatch.setattr(mongo_mda.projections, "transformer", lambda src, dst: transformer)
    mongo_mda._reproject_box([0, 0, 4_000_000, 4_000_000], "EPSG:3857", "EPSG:3575")
    assert transformer.points == 161


@pytest.mark.asyncio
async def test_map_assets_are_found_by_a_view_much_wider_than_the_world(products):
    await products.insert_one(make_document(bounds=(0.0, -2_000_000.0, 500_000.0, -1_500_000.0)))
    mda = MongoMetadataRepository(products)
    assets = await mda.get_map_assets("sar-ice-log", [-1e8, 1e6, 1e8, 3e7],
                                      datetime(2026, 12, 1), datetime(2026, 12, 31), src_srid=3857)
    assert [asset["filename"] for asset in assets] == ["/data/scene.tiff"]


@pytest.mark.asyncio
@pytest.mark.parametrize("bbox", [
    [float("nan"), 0.0, 1.0, 1.0],
    [float("-inf"), float("-inf"), float("inf"), float("inf")],
])
async def test_map_assets_are_empty_for_a_box_that_is_not_finite(products, bbox):
    await products.insert_one(make_document())
    mda = MongoMetadataRepository(products)
    assert await mda.get_map_assets("sar-ice-log", bbox, datetime(2026, 12, 1), datetime(2026, 12, 31)) == []


WHOLE_DAY = (datetime(2026, 12, 9, 0, 0), datetime(2026, 12, 10, 0, 0))


@pytest.mark.asyncio
async def test_scene_at_a_point_is_the_newest_one_covering_it(products):
    await products.insert_many([
        make_document(uri="/data/old.tiff", start_time=datetime(2026, 12, 9, 10, 0)),
        make_document(uri="/data/new.tiff", start_time=datetime(2026, 12, 9, 16, 0)),
        make_document(uri="/data/newest_elsewhere.tiff", start_time=datetime(2026, 12, 9, 18, 0),
                      bounds=(500_000.0, 0.0, 600_000.0, 100_000.0)),
    ])
    mda = MongoMetadataRepository(products)
    scene = await mda.get_scene_at("sar-ice-log", 50_000.0, 50_000.0, *WHOLE_DAY)
    assert scene["time"] == datetime(2026, 12, 9, 16, 0)


@pytest.mark.asyncio
async def test_scene_at_a_point_tells_the_platform_and_mode(products):
    document = make_document()
    document["instrument_mode"] = "ScanSAR Wide"
    await products.insert_one(document)
    mda = MongoMetadataRepository(products)
    scene = await mda.get_scene_at("sar-ice-log", 50_000.0, 50_000.0, *WHOLE_DAY)
    assert scene["platform_name"] == "RS02"
    assert scene["instrument_mode"] == "ScanSAR Wide"


@pytest.mark.asyncio
async def test_scene_at_a_point_is_none_where_no_scene_has_data(products):
    await products.insert_one(make_document())
    mda = MongoMetadataRepository(products)
    assert await mda.get_scene_at("sar-ice-log", 900_000.0, 50_000.0, *WHOLE_DAY) is None


@pytest.mark.asyncio
async def test_scene_at_a_point_uses_the_footprint_outline_and_not_its_bounding_box(products):
    triangle = "POLYGON((0 0, 100000 0, 0 100000, 0 0))"
    await products.insert_one(make_document(geometry=triangle))
    mda = MongoMetadataRepository(products)
    assert await mda.get_scene_at("sar-ice-log", 90_000.0, 90_000.0, *WHOLE_DAY) is None
    assert await mda.get_scene_at("sar-ice-log", 10_000.0, 10_000.0, *WHOLE_DAY) is not None


@pytest.mark.asyncio
async def test_scene_at_a_point_respects_the_time_window_and_the_layer(products):
    await products.insert_many([
        make_document(uri="/data/early.tiff", start_time=datetime(2026, 12, 8, 10, 0)),
        make_document(uri="/data/other.tiff", start_time=datetime(2026, 12, 9, 10, 0), productname="other"),
    ])
    mda = MongoMetadataRepository(products)
    assert await mda.get_scene_at("sar-ice-log", 50_000.0, 50_000.0, *WHOLE_DAY) is None


@pytest.mark.asyncio
async def test_scene_at_a_point_given_in_another_crs(products):
    await products.insert_one(make_document(bounds=(-100_000.0, -2_100_000.0, 100_000.0, -1_900_000.0)))
    mda = MongoMetadataRepository(products)
    # 10 E, 72 N is about (0, -2 000 000) in EPSG:3575.
    assert await mda.get_scene_at("sar-ice-log", 10.0, 72.0, *WHOLE_DAY, src_srid=4326) is not None
    assert await mda.get_scene_at("sar-ice-log", 60.0, 72.0, *WHOLE_DAY, src_srid=4326) is None


@pytest.mark.asyncio
async def test_scene_at_a_point_that_cannot_be_projected_is_none(products):
    await products.insert_one(make_document())
    mda = MongoMetadataRepository(products)
    assert await mda.get_scene_at("sar-ice-log", float("nan"), 0.0, *WHOLE_DAY) is None


@pytest.mark.asyncio
async def test_documents_that_name_no_file_are_left_out(products):
    nameless = make_document(start_time=datetime(2026, 12, 9, 20, 0))
    del nameless["uri"]
    await products.insert_many([make_document(uri="/data/a.tiff", start_time=datetime(2026, 12, 9, 16, 0)), nameless])
    mda = MongoMetadataRepository(products)
    window = (datetime(2026, 12, 9), datetime(2026, 12, 10))
    assets = await mda.get_map_assets("sar-ice-log", [0, 0, 100_000, 100_000], *window)
    assert [asset["filename"] for asset in assets] == ["/data/a.tiff"]
    assert await mda.get_latest_time("sar-ice-log") == datetime(2026, 12, 9, 16, 0)
    assert (await mda.get_scene_at("sar-ice-log", 50_000, 50_000, *window))["time"] == datetime(2026, 12, 9, 16, 0)
    assert (await mda.get_layers())[0]["end_time"] == datetime(2026, 12, 9, 16, 0)


# In EPSG:3031 (Antarctic polar stereographic): a box around 45°E, 75°S.
ANTARCTIC_3031 = (1_000_000.0, 1_000_000.0, 1_400_000.0, 1_400_000.0)


@pytest.mark.asyncio
async def test_a_layer_is_served_from_footprints_in_whichever_projection_they_are_in(products):
    await products.insert_one(make_document(uri="/data/south.tiff", productname="south-ice", bounds=ANTARCTIC_3031,
                                            crs="EPSG:3031"))
    mda = MongoMetadataRepository(products)

    async def found(bbox, srid):
        return [asset["filename"] for asset in await mda.get_map_assets("south-ice", bbox, *WINDOW, src_srid=srid)]

    assert await found([1_100_000, 1_100_000, 1_200_000, 1_200_000], 3031) == ["/data/south.tiff"]
    assert await found([40.0, -80.0, 50.0, -70.0], 4326) == ["/data/south.tiff"]
    assert await found([-50.0, -80.0, -40.0, -70.0], 4326) == []
    assert await mda.get_latest_time("south-ice") == datetime(2026, 12, 9, 16, 14, 17)
    scene = await mda.get_scene_at("south-ice", 1_200_000, 1_200_000, *WINDOW, src_srid=3031)
    assert scene["time"] == datetime(2026, 12, 9, 16, 14, 17)


@pytest.mark.asyncio
async def test_layers_tell_the_projection_their_bounding_box_is_in(products):
    await products.insert_many([
        make_document(uri="/data/north.tiff", bounds=(0, 10, 100, 200)),
        make_document(uri="/data/south.tiff", productname="south-ice", bounds=ANTARCTIC_3031, crs="EPSG:3031"),
    ])
    layers = {layer["layer_name"]: layer for layer in await MongoMetadataRepository(products).get_layers()}
    assert layers["sar-ice-log"]["bbox_crs"] == "EPSG:3575"
    assert layers["south-ice"]["bbox_crs"] == "EPSG:3031"
    assert layers["south-ice"]["bbox"] == "BOX(1000000.0 1000000.0, 1400000.0 1400000.0)"


@pytest.mark.asyncio
async def test_a_layer_with_footprints_in_two_projections_uses_that_of_its_newest_scene_and_says_so(products, caplog):
    await products.insert_many([
        make_document(uri="/data/old.tiff", bounds=ANTARCTIC_3031, start_time=datetime(2026, 12, 9, 16, 10)),
        make_document(uri="/data/new.tiff", bounds=ANTARCTIC_3031, crs="EPSG:3031",
                      start_time=datetime(2026, 12, 9, 16, 20)),
    ])
    mda = MongoMetadataRepository(products)
    with caplog.at_level("WARNING", logger="sat_wms"):
        for _ in range(3):
            assets = await mda.get_map_assets("sar-ice-log", list(ANTARCTIC_3031), *WINDOW, src_srid=3031)
    assert [asset["filename"] for asset in assets] == ["/data/new.tiff"]
    (layer,) = await mda.get_layers()
    assert layer["bbox_crs"] == "EPSG:3031"
    warnings = [message for message in caplog.messages if "sar-ice-log" in message]
    assert len(warnings) == 1
    assert "EPSG:3575" in warnings[0]
    assert "EPSG:3031" in warnings[0]


_QUERY_PARTS = ("find", "aggregate", "distinct", "filter", "sort", "projection", "limit", "pipeline", "key", "query",
                "cursor")


async def _indexes_the_database_weighs(products, queries):
    """Run catalogue queries and return the names of the indexes the database considered for them."""
    database = products.database
    await database.command("profile", 2)
    try:
        await queries()
    finally:
        await database.command("profile", 0)
    weighed = set()
    async for entry in database["system.profile"].find({"ns": products.full_name}):
        command = {part: entry["command"][part] for part in _QUERY_PARTS if part in entry["command"]}
        if next(iter(command), None) not in ("find", "aggregate", "distinct"):
            continue
        plans = await database.command("explain", command, verbosity="allPlansExecution")
        weighed.update(_index_names(plans))
    return weighed


def _index_names(plans):
    if isinstance(plans, dict):
        for key, value in plans.items():
            if key == "indexName":
                yield value
            else:
                yield from _index_names(value)
    elif isinstance(plans, list):
        for plan in plans:
            yield from _index_names(plan)


@pytest.mark.asyncio
async def test_an_index_on_the_uri_is_never_weighed_against_that_on_the_footprints(products):
    """Recorders index the uri of every file: walking that index means reading the whole collection."""
    await products.insert_many(
        [make_document(uri=f"/data/{number}.tiff") for number in range(5)]
        + [{"uri": f"/data/other{number}.nc", "productname": "other", "start_time": datetime(2026, 12, 9, 16)}
           for number in range(50)])
    await products.create_index([("uri", 1)])
    await products.create_index([("footprint.crs", 1), ("productname", 1), ("start_time", -1)])
    mda = MongoMetadataRepository(products)

    async def queries():
        assert len(await mda.get_layers()) == 1
        assert await mda.get_latest_time("sar-ice-log") is not None
        assert len(await mda.get_map_assets("sar-ice-log", [0, 0, 50_000, 50_000], *WINDOW, src_srid=3575)) == 5
        assert await mda.get_scene_at("sar-ice-log", 10.0, 10.0, *WINDOW, src_srid=3575) is not None

    weighed = await _indexes_the_database_weighs(products, queries)
    assert weighed == {"footprint.crs_1_productname_1_start_time_-1"}


def _of_sensor(sensor, **kwargs):
    return make_document(**kwargs) | {"sensor": sensor}


async def _seen(mda, layer="sar-ice-log"):
    """What a catalogue shows of a layer: whether it is listed, its latest time, its files and the scene at a point."""
    listed = layer in [summary["layer_name"] for summary in await mda.get_layers()]
    files = [asset["filename"] for asset in await mda.get_map_assets(layer, [0, 0, 50_000, 50_000], *WINDOW,
                                                                    src_srid=3575)]
    scene = await mda.get_scene_at(layer, 10.0, 10.0, *WINDOW, src_srid=3575)
    return listed, await mda.get_latest_time(layer), files, scene


@pytest.mark.asyncio
async def test_a_catalogue_for_one_sensor_leaves_out_the_files_of_the_others(products):
    await products.insert_many([
        _of_sensor("sar", uri="/data/sar.tiff", start_time=datetime(2026, 12, 9, 16, 10)),
        _of_sensor("viirs", uri="/data/viirs.tiff", start_time=datetime(2026, 12, 9, 16, 20)),
        make_document(uri="/data/unknown.tiff", start_time=datetime(2026, 12, 9, 16, 30)),
        _of_sensor("viirs", uri="/data/overview.tiff", productname="overview"),
    ])
    listed, latest, files, scene = await _seen(MongoMetadataRepository(products, sensor="sar"))
    assert listed
    assert latest == datetime(2026, 12, 9, 16, 10)
    assert files == ["/data/sar.tiff"]
    assert scene["time"] == datetime(2026, 12, 9, 16, 10)
    assert await _seen(MongoMetadataRepository(products, sensor="sar"), "overview") == (False, None, [], None)


@pytest.mark.asyncio
async def test_a_file_recorded_with_a_list_of_sensors_belongs_to_each_of_them(products):
    await products.insert_one(_of_sensor(["sar", "altimeter"], uri="/data/both.tiff"))
    assert (await _seen(MongoMetadataRepository(products, sensor="sar")))[2] == ["/data/both.tiff"]
    assert (await _seen(MongoMetadataRepository(products, sensor="viirs")))[2] == []


@pytest.mark.asyncio
async def test_a_catalogue_for_some_products_leaves_out_the_others(products):
    await products.insert_many([
        make_document(uri="/data/ice.tiff"),
        make_document(uri="/data/hh.tiff", productname="HH"),
        make_document(uri="/data/overview.tiff", productname="overview"),
    ])
    mda = MongoMetadataRepository(products, products=["sar-ice-log", "HH"])
    assert sorted(layer["layer_name"] for layer in await mda.get_layers()) == ["HH", "sar-ice-log"]
    assert (await _seen(mda, "HH"))[2] == ["/data/hh.tiff"]
    assert await _seen(mda, "overview") == (False, None, [], None)


@pytest.mark.asyncio
async def test_a_catalogue_without_a_selection_shows_every_sensor_and_product(products):
    await products.insert_many([_of_sensor("sar", uri="/data/sar.tiff"),
                                _of_sensor("viirs", uri="/data/overview.tiff", productname="overview")])
    mda = MongoMetadataRepository(products, sensor="", products=[])
    assert sorted(layer["layer_name"] for layer in await mda.get_layers()) == ["overview", "sar-ice-log"]


@pytest.mark.asyncio
async def test_selecting_a_sensor_and_products_weighs_no_index_but_that_on_the_footprints(products):
    await products.insert_many(
        [_of_sensor("sar", uri=f"/data/{number}.tiff") for number in range(5)]
        + [{"uri": f"/data/other{number}.nc", "productname": "other", "sensor": "viirs",
            "start_time": datetime(2026, 12, 9, 16)} for number in range(50)])
    for key in ("uri", "sensor"):
        await products.create_index([(key, 1)])
    await products.create_index([("footprint.crs", 1), ("productname", 1), ("start_time", -1)])
    mda = MongoMetadataRepository(products, sensor="sar", products=["sar-ice-log"])

    async def queries():
        assert await _seen(mda) == (True, datetime(2026, 12, 9, 16, 14, 17), [f"/data/{n}.tiff" for n in range(5)],
                                    {"time": datetime(2026, 12, 9, 16, 14, 17), "platform_name": "RS02"})

    assert await _indexes_the_database_weighs(products, queries) == {"footprint.crs_1_productname_1_start_time_-1"}
