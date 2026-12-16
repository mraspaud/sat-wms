"""GetFeatureInfo request handler: which scene of the mosaic is shown at a point of a map.

The answer comes from the catalogue alone (the newest scene of the time window whose footprint
covers the point), no image is opened. Along a scene's edge, where a footprint can be slightly
wider than the data, the map may therefore show the scene underneath.
"""
import json
from datetime import timedelta, timezone

from fastapi import Response

from sat_wms.getmap import WmsRequestError, _parse_params
from sat_wms.time_utils import parse_time_window
from sat_wms.xml_templates import TEMPLATES

INFO_FORMATS = ("application/json", "text/html", "text/plain")

# The answer changes when a newer scene arrives over the point.
_CACHE_CONTROL = "public, max-age=60"


async def generate_feature_info(mda, params: dict, duration: timedelta, *, layer_title: str | None = None) -> Response:
    """Handle a WMS GetFeatureInfo request.

    `layer_title` is the name of the layer as the client knows it, when it differs from LAYERS.

    Raises:
        WmsRequestError: on missing, malformed, or out-of-range parameters.
    """
    if "QUERY_LAYERS" in params:
        params = params | {"LAYERS": params["QUERY_LAYERS"]}
    wms = _parse_params(params)
    info_format = params.get("INFO_FORMAT") or INFO_FORMATS[0]
    if info_format not in INFO_FORMATS:
        raise WmsRequestError(f"INFO_FORMAT must be one of {', '.join(INFO_FORMATS)}.", code="InvalidFormat")
    x, y = _clicked_point(params, wms)
    try:
        start_dt, end_dt = parse_time_window(params.get("TIME"), duration)
    except ValueError as exc:
        raise WmsRequestError(str(exc)) from exc

    scene = await mda.get_scene_at(wms.layer_name, x, y, start_dt, end_dt, src_srid=wms.srid)
    properties = _properties(layer_title or wms.layer_name, scene)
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
    return {"layer": layer_title, **{key: _as_text(value) for key, value in scene.items()}}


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
