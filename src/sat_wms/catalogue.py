"""What the server asks of a catalogue of scenes, whichever database it is kept in."""
import logging
from datetime import datetime
from typing import Protocol

logger = logging.getLogger(__name__)

# The projection the bounding box of a layer is in when its catalogue does not name one.
DEFAULT_BBOX_CRS = "EPSG:3575"


def bbox_crs_of(layer: dict) -> str:
    """Return the projection the bounding box of a layer summary is in."""
    return layer.get("bbox_crs", DEFAULT_BBOX_CRS)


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
        self, layer_name: str, bbox_list: list[float], start_dt: datetime, end_dt: datetime, src_srid: int,
    ) -> list[dict]:
        """List the scenes of the time window that intersect the box, newest first.

        The box is given in EPSG:`src_srid`. Each scene has its ``filename``, its ``bbox``
        (minx, miny, maxx, maxy) and the ``bbox_srid`` that bbox is in.
        """

    async def get_scene_at(
        self, layer_name: str, x: float, y: float, start_dt: datetime, end_dt: datetime, src_srid: int,
    ) -> dict | None:
        """Describe the newest scene of the time window whose footprint covers the point, or None.

        The point is given in EPSG:`src_srid`. The description has the ``time`` of the scene
        and, where the backend records them, its ``platform_name`` and ``instrument_mode``.
        """


class LayerProjections:
    """Settles which projection a layer is served from when its footprints are in several.

    A layer is expected to keep its footprints in one projection. When it has them in several,
    those in the projection of its newest scene are served, and a warning says so, once for
    each layer and set of projections.
    """

    def __init__(self):
        """Start with nothing reported."""
        self._reported = {}

    def report(self, layer_name: str, found: list[str], used: str | None) -> None:
        """Warn that the layer has footprints in the projections `found`, if several and not said before."""
        found = sorted(found)
        if len(found) > 1 and self._reported.get(layer_name) != (found, used):
            logger.warning("Layer %s has footprints in several projections (%s): only those in %s, "
                           "the projection of its newest scene, are served.", layer_name, ", ".join(found), used)
        self._reported[layer_name] = (found, used)

    def summarise(self, groups: list[dict]) -> list[dict]:
        """Turn summaries per layer and projection into one per layer, that of the projection of its newest scene.

        Each group has ``layer_name``, ``start_time``, ``end_time``, ``bbox`` and ``bbox_crs``.
        """
        by_layer = {}
        for group in groups:
            by_layer.setdefault(group["layer_name"], []).append(group)
        layers = []
        for name, layer_groups in by_layer.items():
            newest = max(layer_groups, key=lambda group: group["end_time"])
            self.report(name, [group["bbox_crs"] for group in layer_groups], newest["bbox_crs"])
            layers.append(newest)
        return layers
