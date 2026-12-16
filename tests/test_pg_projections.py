"""The PostGIS catalogue serves a layer from footprints in whichever projection they are stored in."""
import math
from datetime import datetime

import pytest

from sat_wms.pg_mda import PooledMetadataRepository

WINDOW = (datetime(2026, 12, 9, 16, 0), datetime(2026, 12, 9, 17, 0))
SVALBARD_3575 = (100_000.0, -1_400_000.0, 400_000.0, -1_100_000.0)
# In EPSG:3031 (Antarctic polar stereographic): a box around 45°E, 75°S.
ANTARCTIC_3031 = (1_000_000.0, 1_000_000.0, 1_400_000.0, 1_400_000.0)


async def _found(mda, layer, bbox, srid):
    return [asset["filename"] for asset in await mda.get_map_assets(layer, bbox, *WINDOW, src_srid=srid)]


@pytest.mark.asyncio
async def test_a_layer_stored_in_the_arctic_projection_is_found(granules):
    await granules("north-ice", datetime(2026, 12, 9, 16, 10), "/data/north.tif", SVALBARD_3575, 3575)
    mda = PooledMetadataRepository(granules.pool)
    assert await _found(mda, "north-ice", [0, -1_500_000, 500_000, -1_000_000], 3575) == ["/data/north.tif"]
    assert await _found(mda, "north-ice", [0.0, 70.0, 30.0, 85.0], 4326) == ["/data/north.tif"]
    assert await _found(mda, "north-ice", [-90.0, 70.0, -60.0, 85.0], 4326) == []


@pytest.mark.asyncio
async def test_a_layer_stored_in_another_projection_is_found_too(granules):
    await granules("south-ice", datetime(2026, 12, 9, 16, 10), "/data/south.tif", ANTARCTIC_3031, 3031)
    mda = PooledMetadataRepository(granules.pool)
    assert await _found(mda, "south-ice", [1_100_000, 1_100_000, 1_200_000, 1_200_000], 3031) == ["/data/south.tif"]
    assert await _found(mda, "south-ice", [40.0, -80.0, 50.0, -70.0], 4326) == ["/data/south.tif"]
    assert await _found(mda, "south-ice", [-50.0, -80.0, -40.0, -70.0], 4326) == []
    scene = await mda.get_scene_at("south-ice", 1_200_000, 1_200_000, *WINDOW, src_srid=3031)
    assert scene["time"] == datetime(2026, 12, 9, 16, 10)
    assert await mda.get_scene_at("south-ice", 100_000, 100_000, *WINDOW, src_srid=3031) is None


@pytest.mark.asyncio
async def test_layers_tell_the_projection_their_bounding_box_is_in(granules):
    await granules("north-ice", datetime(2026, 12, 9, 16, 10), "/data/north.tif", SVALBARD_3575, 3575)
    await granules("south-ice", datetime(2026, 12, 9, 16, 10), "/data/south.tif", ANTARCTIC_3031, 3031)
    layers = {layer["layer_name"]: layer for layer in await PooledMetadataRepository(granules.pool).get_layers()}
    assert layers["north-ice"]["bbox_crs"] == "EPSG:3575"
    assert layers["south-ice"]["bbox_crs"] == "EPSG:3031"
    assert layers["south-ice"]["bbox"] == "BOX(1000000 1000000,1400000 1400000)"


@pytest.mark.asyncio
async def test_a_layer_stored_in_two_projections_uses_that_of_its_newest_scene_and_says_so(granules, caplog):
    await granules("ice", datetime(2026, 12, 9, 16, 10), "/data/old.tif", ANTARCTIC_3031, 3575)
    await granules("ice", datetime(2026, 12, 9, 16, 20), "/data/new.tif", ANTARCTIC_3031, 3031)
    mda = PooledMetadataRepository(granules.pool)
    with caplog.at_level("WARNING", logger="sat_wms"):
        for _ in range(3):
            (layer,) = await mda.get_layers()
    assert layer["bbox_crs"] == "EPSG:3031"
    assert layer["start_time"] == datetime(2026, 12, 9, 16, 20)
    assert await _found(mda, "ice", list(ANTARCTIC_3031), 3031) == ["/data/new.tif"]
    scene = await mda.get_scene_at("ice", 1_200_000, 1_200_000, *WINDOW, src_srid=3031)
    assert scene["time"] == datetime(2026, 12, 9, 16, 20)
    warnings = [message for message in caplog.messages if "Layer ice " in message]
    assert len(warnings) == 1
    assert "EPSG:3575" in warnings[0]
    assert "EPSG:3031" in warnings[0]


@pytest.mark.asyncio
async def test_a_request_on_the_other_side_of_the_earth_finds_nothing(granules):
    await granules("south-ice", datetime(2026, 12, 9, 16, 10), "/data/south.tif", ANTARCTIC_3031, 3031)
    mda = PooledMetadataRepository(granules.pool)
    assert await _found(mda, "south-ice", list(SVALBARD_3575), 3575) == []
    assert await mda.get_scene_at("south-ice", 200_000, -1_200_000, *WINDOW, src_srid=3575) is None


@pytest.mark.asyncio
async def test_a_footprint_over_a_pole_is_found_from_a_projection_the_pole_has_no_place_in(granules):
    """The South Pole cannot be placed in Web Mercator: the scene is still found, from the rest of its outline."""
    await granules("south-ice", datetime(2026, 12, 9, 16, 10), "/data/pole.tif", (-200_000, -200_000, 400_000, 400_000),
                   3031)
    mda = PooledMetadataRepository(granules.pool)
    (asset,) = await mda.get_map_assets("south-ice", [0.0, -20_000_000.0, 10_000_000.0, -15_000_000.0], *WINDOW,
                                        src_srid=3857)
    assert asset["filename"] == "/data/pole.tif"
    assert all(map(math.isfinite, asset["bbox"]))


@pytest.mark.asyncio
async def test_a_footprint_with_a_corner_that_has_no_place_in_the_projection_of_the_request_is_still_found(granules):
    """The South Pole is at the antipode of the centre of EPSG:3575, where that projection has no point."""
    await granules("south-ice", datetime(2026, 12, 9, 16, 10), "/data/pole.tif", (0.0, 0.0, 1_200_000.0, 1_200_000.0),
                   3031)
    mda = PooledMetadataRepository(granules.pool)
    # In EPSG:3575, a box around 45°E between 70°S and 81°S, close to where the projection ends.
    (asset,) = await mda.get_map_assets("south-ice", [6.9e6, -10.4e6, 7.3e6, -9.8e6], *WINDOW, src_srid=3575)
    assert asset["filename"] == "/data/pole.tif"
    assert all(map(math.isfinite, asset["bbox"]))


@pytest.mark.asyncio
async def test_a_box_that_has_no_place_in_the_projection_of_the_layer_finds_the_scenes_of_the_time_window(granules):
    """A box wider than the whole of EPSG:3575 cannot be put in another projection: it is taken to cover everything."""
    await granules("south-ice", datetime(2026, 12, 9, 16, 10), "/data/south.tif", ANTARCTIC_3031, 3031)
    await granules("south-ice", datetime(2026, 12, 9, 18, 10), "/data/later.tif", ANTARCTIC_3031, 3031)
    mda = PooledMetadataRepository(granules.pool)
    assert await _found(mda, "south-ice", [-13e6, -13e6, 13e6, 13e6], 3575) == ["/data/south.tif"]


@pytest.mark.asyncio
async def test_a_point_that_has_no_place_in_the_projection_of_the_layer_finds_nothing(granules):
    await granules("south-ice", datetime(2026, 12, 9, 16, 10), "/data/south.tif", ANTARCTIC_3031, 3031)
    mda = PooledMetadataRepository(granules.pool)
    assert await mda.get_scene_at("south-ice", 13e6, 13e6, *WINDOW, src_srid=3575) is None
