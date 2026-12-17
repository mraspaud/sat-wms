"""GetFeatureInfo request handlers: which scene of the mosaic is shown at a point of a map or a tile.

The answer comes from the catalogue alone (the newest scene of the time window whose footprint
covers the point), no image is opened. Along a scene's edge, where a footprint can be slightly
wider than the data, the map may therefore show the scene underneath.
"""
import json
from datetime import timedelta, timezone

import morecantile
from fastapi import Response

from sat_wms import timings
from sat_wms.catalogue import Catalogue
from sat_wms.credits import credit_of
from sat_wms.getmap import WmsRequestError, parse_wms_params
from sat_wms.rendering import INFO_FORMATS
from sat_wms.time_utils import parse_time_window
from sat_wms.wmts import TileCoord, ows_exception, validate_tile
from sat_wms.xml_templates import TEMPLATES

# The answer changes when a newer scene arrives over the point.
_CACHE_CONTROL = "public, max-age=60"


async def generate_feature_info(
    mda: Catalogue, params: dict, duration: timedelta, *, layer_title: str | None = None,
) -> Response:
    """Handle a WMS GetFeatureInfo request.

    `layer_title` is the name of the layer as the client knows it, when it differs from LAYERS.

    Raises:
        WmsRequestError: on missing, malformed, or out-of-range parameters.
    """
    if "QUERY_LAYERS" in params:
        params = params | {"LAYERS": params["QUERY_LAYERS"]}
    wms = parse_wms_params(params)
    info_format = params.get("INFO_FORMAT") or INFO_FORMATS[0]
    if info_format not in INFO_FORMATS:
        raise WmsRequestError(f"INFO_FORMAT must be one of {', '.join(INFO_FORMATS)}.", code="InvalidFormat")
    x, y = _clicked_point(params, wms)
    try:
        start_dt, end_dt = parse_time_window(params.get("TIME"), duration)
    except ValueError as exc:
        raise WmsRequestError(str(exc)) from exc

    return await _describe_scene(mda, wms.layer_name, (x, y), wms.srid, (start_dt, end_dt), info_format,
                                 layer_title)


async def generate_tile_feature_info(
    mda: Catalogue, layer: str, tile: TileCoord, pixel: tuple[str, str], duration: timedelta, *,
    time_str: str | None = None, info_format: str | None = None, layer_title: str | None = None,
    max_zoom: int,
) -> Response:
    """Handle a WMTS GetFeatureInfo request for `pixel`, the (I, J) column and row of a pixel of `tile`.

    Mistakes in the request are answered with an OWS exception report.
    """
    tms, error = validate_tile(tile, max_zoom)
    if error is not None:
        return error
    info_format = info_format or INFO_FORMATS[0]
    if info_format not in INFO_FORMATS:
        return ows_exception(f"InfoFormat must be one of {', '.join(INFO_FORMATS)}.", "InvalidParameterValue")
    try:
        column, row = int(pixel[0]), int(pixel[1])
    except (TypeError, ValueError):
        return ows_exception("I and J must be the column and row of a pixel of the tile.", "InvalidParameterValue")
    matrix = tms.matrix(tile.z)
    if not (0 <= column < matrix.tileWidth and 0 <= row < matrix.tileHeight):
        return ows_exception(f"I and J must be within the {matrix.tileWidth} columns by {matrix.tileHeight} rows "
                              "of a tile.", "PointIJOutOfRange")
    try:
        window = parse_time_window(time_str, duration)
    except ValueError as exc:
        return ows_exception(str(exc), "InvalidParameterValue")

    bounds = tms.xy_bounds(morecantile.Tile(tile.x, tile.y, tile.z))
    point = (bounds.left + (column + 0.5) / matrix.tileWidth * (bounds.right - bounds.left),
             bounds.top - (row + 0.5) / matrix.tileHeight * (bounds.top - bounds.bottom))
    return await _describe_scene(mda, layer, point, tms.crs.to_epsg(), window, info_format, layer_title)


async def _describe_scene(mda: Catalogue, layer_name, point, srid, window, info_format, layer_title) -> Response:
    """Ask the catalogue for the scene shown at `point` and describe it in `info_format`."""
    x, y = point
    with timings.stage("catalogue"):
        scene = await mda.get_scene_at(layer_name, x, y, *window, src_srid=srid)
    properties = _properties(layer_title or layer_name, scene)
    return Response(content=_RENDERERS[info_format](properties, x, y), media_type=info_format,
                    headers={"Cache-Control": _CACHE_CONTROL})


def _clicked_point(params: dict, wms) -> tuple[float, float]:
    """Map coordinates (easting first) of the centre of pixel I, J of the map."""
    try:
        column, row = int(params["I"]), int(params["J"])
    except (KeyError, ValueError) as exc:
        raise WmsRequestError(f"I and J must be the column and row of a pixel of the map: {exc}",
                              code="InvalidPoint") from exc
    if not (0 <= column < wms.width and 0 <= row < wms.height):
        raise WmsRequestError("I and J must be within the WIDTH and HEIGHT of the map.", code="InvalidPoint")
    minx, miny, maxx, maxy = wms.bbox
    return (minx + (column + 0.5) / wms.width * (maxx - minx),
            maxy - (row + 0.5) / wms.height * (maxy - miny))


def _properties(layer_title: str, scene: dict | None) -> dict | None:
    """What is told about the scene, as text, or None when there is no scene."""
    if scene is None:
        return None
    properties = {"layer": layer_title, **{key: _as_text(value) for key, value in scene.items()}}
    credit = credit_of(scene.get("platform_name"), scene["time"]) if "time" in scene else None
    if credit:
        properties["credit"] = credit
    return properties


def _as_text(value) -> str:
    if hasattr(value, "isoformat"):
        if value.tzinfo is not None:
            value = value.astimezone(timezone.utc).replace(tzinfo=None)
        return value.isoformat(timespec="seconds") + "Z"
    return str(value)


def _as_json(properties, x, y) -> str:
    features = []
    if properties is not None:
        features.append({"type": "Feature", "geometry": {"type": "Point", "coordinates": [x, y]},
                         "properties": properties})
    return json.dumps({"type": "FeatureCollection", "features": features})


def _as_html(properties, x, y) -> str:
    return TEMPLATES.get_template("feature_info.html.j2").render(properties=properties)


def _as_plain_text(properties, x, y) -> str:
    if properties is None:
        return "No data at this point.\n"
    return "".join(f"{key}: {value}\n" for key, value in properties.items())


_RENDERERS = {"application/json": _as_json, "text/html": _as_html, "text/plain": _as_plain_text}
