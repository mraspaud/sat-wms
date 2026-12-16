"""What the server asks of a catalogue of scenes, whichever database it is kept in."""
from datetime import datetime
from typing import Protocol

# The projection the bounding box of a layer is in when its catalogue does not name one.
DEFAULT_BBOX_CRS = "EPSG:3575"


class Catalogue(Protocol):
    """The queries a catalogue backend (PostGIS, MongoDB or a CSV file) answers."""

    async def get_layers(self) -> list[dict]:
        """Summarise each layer: ``layer_name``, ``start_time``, ``end_time`` and ``bbox``.

        The bbox is a PostGIS ``BOX(minx miny, maxx maxy)`` string in the projection named by
        ``bbox_crs``, EPSG:3575 when the summary has no such entry.
        """

    async def get_latest_time(self, layer_name: str) -> datetime | None:
        """Return the time of the newest scene of a layer, or None if it has none."""

    async def get_map_assets(
        self, layer_name: str, bbox_list: list[float], start_dt: datetime, end_dt: datetime, src_srid: int = 3575,
    ) -> list[dict]:
        """List the scenes of the time window that intersect the box, newest first.

        The box is given in EPSG:`src_srid`. Each scene has its ``filename``, its ``bbox``
        (minx, miny, maxx, maxy) and the ``bbox_srid`` that bbox is in.
        """

    async def get_scene_at(
        self, layer_name: str, x: float, y: float, start_dt: datetime, end_dt: datetime, src_srid: int = 3575,
    ) -> dict | None:
        """Describe the newest scene of the time window whose footprint covers the point, or None.

        The point is given in EPSG:`src_srid`. The description has the ``time`` of the scene
        and, where the backend records them, its ``platform_name`` and ``instrument_mode``.
        """
