"""The tile grid made for a projection covers the area the projection is meant for."""
import pytest
from pyproj import Transformer

from sat_wms.tms_registry import build_registry, get_by_epsg

AROUND_THE_POLE = {"Svalbard": (16.0, 78.5), "Oulu": (25.5, 65.0), "the Kara Sea": (70.0, 75.0),
                   "the Laptev Sea": (125.0, 75.0), "the Bering Strait": (-169.0, 66.0),
                   "Baffin Bay": (-65.0, 73.0), "the east of Greenland": (-25.0, 72.0), "Iceland": (-18.5, 65.0)}
FINLAND = {"Utsjoki": (27.0, 69.9), "Hanko": (23.0, 59.85), "the Åland Sea": (19.2, 60.2), "Ilomantsi": (31.5, 62.7),
           "the Bothnian Bay": (22.0, 65.0)}
ESTONIA = {"Narva": (28.15, 59.4), "Kuressaare": (22.5, 58.25), "Valga": (26.05, 57.8), "Tallinn": (24.75, 59.44)}


def _places_outside_the_grid(epsg, places):
    build_registry([f"EPSG:{epsg}"])
    extent = get_by_epsg(epsg).xy_bbox
    to_projection = Transformer.from_crs(4326, epsg, always_xy=True)
    outside = []
    for name, lon_lat in places.items():
        x, y = to_projection.transform(*lon_lat)
        if not (extent.left <= x <= extent.right and extent.bottom <= y <= extent.top):
            outside.append(name)
    return outside


@pytest.mark.parametrize("epsg", [3411, 3413])
def test_the_grid_of_a_polar_projection_goes_all_around_the_pole(epsg):
    assert _places_outside_the_grid(epsg, AROUND_THE_POLE) == []


@pytest.mark.parametrize(("epsg", "places"), [(3067, FINLAND), (3301, ESTONIA)])
def test_the_grid_of_a_national_projection_covers_the_country(epsg, places):
    assert _places_outside_the_grid(epsg, places) == []


THE_BALTIC_SEA = {"Gdansk": (18.6, 54.4), "Copenhagen": (12.6, 55.7), "Stockholm": (18.1, 59.3), "Oulu": (25.5, 65.0),
                  "Saint Petersburg": (30.3, 59.9), "Riga": (24.1, 56.95)}
THE_NORDIC_SEAS = {"Bergen": (5.3, 60.4), "Tromsø": (19.0, 69.7), "the south of Svalbard": (16.0, 77.0),
                   "the White Sea": (38.0, 65.5), "Gdansk": (18.6, 54.4)}
AT_54_NORTH = {f"54°N {lon}°E": (lon, 54.0) for lon in (-135, -90, -45, 0, 45, 90, 135, 180)}


@pytest.mark.parametrize(("epsg", "places"), [(3301, THE_BALTIC_SEA), (3067, THE_NORDIC_SEAS), (3411, AT_54_NORTH)])
def test_the_grid_of_a_projection_reaches_into_the_surroundings_of_its_area(epsg, places):
    """A view is not cut where the official area of the projection ends: the seas around a country are in its grid."""
    assert _places_outside_the_grid(epsg, places) == []
