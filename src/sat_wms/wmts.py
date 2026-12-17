"""WMTS 1.0.0 request handlers."""
import asyncio
import functools
import hashlib
import os
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import timedelta

import morecantile
import numpy as np
import pyproj
from async_lru import alru_cache
from fastapi import Response
from rio_tiler.errors import TileOutsideBounds

from sat_wms import timings
from sat_wms.catalogue import Catalogue, bbox_crs_of
from sat_wms.config import config, get_supported_crs
from sat_wms.credits import credits_of_layer
from sat_wms.postgis_utils import parse_postgis_box
from sat_wms.rendering import (
    DEFAULT_RENDER_OPTIONS,
    INFO_EXTENSIONS,
    MEDIA_TYPES,
    READ_POOL,
    RenderOptions,
    RenderRefusedError,
    allowed_assets,
    cache_control,
    composite_images,
    empty_image,
    encode_image,
    is_range_probe,
    range_probe_response,
    read_cog,
    render_slot,
)
from sat_wms.tile_cache import TileCache
from sat_wms.time_utils import (
    _to_iso_duration,
    ceil_dt,
    compute_snapshot_times,
    floor_dt,
    parse_duration,
    parse_time_window,
)
from sat_wms.tms_registry import all_tms, build_registry, get_by_name
from sat_wms.xml_templates import TEMPLATES

TYPE_CHECKING = False
if TYPE_CHECKING:
    from rio_tiler.models import ImageData


_TILE_SIZE = 256


@dataclass(frozen=True)
class TileCoord:
    """A WMTS tile address: tile-matrix-set id plus zoom/row/column."""

    tms_id: str
    z: int
    y: int
    x: int


async def generate_wmts_capabilities(
    mda: Catalogue,
    request=None,
    online_resource: str | None = None,
    supported_crs: list[str] | None = None,
    interval_min: int = 10,
    force_webp: bool = False,
    wmts_max_zoom: int = 9,
    duration_str: str | None = None,
    layer_name_prefix: str = "",
) -> Response:
    """Render the WMTS 1.0.0 GetCapabilities document."""
    build_registry(supported_crs if supported_crs is not None else get_supported_crs())

    base_title = config.get("wms_title")
    title = f"{base_title} ({duration_str})" if duration_str else base_title

    raw_layers = await mda.get_layers()
    stepped = config.get("timestep_mode") == "stepped"
    layers = []
    for layer in raw_layers:
        lon_min, lat_min, lon_max, lat_max = _bbox_to_wgs84(layer["bbox"], bbox_crs_of(layer))
        entry = {
            "layer_name": layer_name_prefix + layer["layer_name"],
            "start_str": floor_dt(layer["start_time"], interval_min).strftime("%Y-%m-%dT%H:%M:00Z"),
            "end_str": layer["end_time"].strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end_range_str": ceil_dt(layer["end_time"], interval_min).strftime("%Y-%m-%dT%H:%M:00Z"),
            "lon_min": lon_min, "lat_min": lat_min,
            "lon_max": lon_max, "lat_max": lat_max,
            "credits": credits_of_layer(layer["start_time"], layer["end_time"]),
            "time_values": None,
        }
        if stepped:
            snapshot_step = parse_duration(config["snapshot_step"])
            snapshot_count = int(config["snapshot_count"])
            times = compute_snapshot_times(layer["end_time"], snapshot_step, snapshot_count)
            entry["time_values"] = [t.strftime("%Y-%m-%dT%H:%M:%SZ") for t in times]
        layers.append(entry)

    service_credits = None
    if raw_layers:
        service_credits = credits_of_layer(min(layer["start_time"] for layer in raw_layers),
                                           max(layer["end_time"] for layer in raw_layers))
    tms_entries = [_tms_entry(t, wmts_max_zoom) for t in all_tms()]
    tile_formats = ["image/webp"] if force_webp else ["image/png", "image/webp"]

    return TEMPLATES.TemplateResponse(
        request,
        "wmts_capabilities.xml.j2",
        context={
            "title": title,
            "online_resource": online_resource or "",
            "layers": layers,
            "credits": service_credits,
            "tms_entries": tms_entries,
            "tile_formats": tile_formats,
            "info_extensions": INFO_EXTENSIONS,
            "interval_iso": _to_iso_duration(interval_min),
        },
        media_type="text/xml",
    )


@functools.lru_cache(maxsize=16)
def _to_wgs84(crs: str) -> pyproj.Transformer:
    return pyproj.Transformer.from_crs(crs, "EPSG:4326", always_xy=True)


def _bbox_to_wgs84(bbox_str: str, crs: str) -> tuple[float, float, float, float]:
    """Reproject a PostGIS BOX string from `crs` to WGS84 lon/lat, for ows:WGS84BoundingBox."""
    minx, miny, maxx, maxy = parse_postgis_box(bbox_str)
    lon_min, lat_min = _to_wgs84(crs).transform(minx, miny)
    lon_max, lat_max = _to_wgs84(crs).transform(maxx, maxy)
    return round(lon_min, 4), round(lat_min, 4), round(lon_max, 4), round(lat_max, 4)


def _tms_entry(tms: morecantile.TileMatrixSet, max_zoom: int) -> dict:
    """Serialise a TileMatrixSet into a template-friendly dict."""
    # OGC URN format: OpenLayers resolves this via ol/proj; the HTTP URI form is not recognised.
    crs_uri = f"urn:ogc:def:crs:EPSG::{tms.crs.to_epsg()}"
    # Detect CRS with non-standard axis order (first axis = northing, e.g. EPSG:3301).
    # OGC WMTS spec requires TopLeftCorner in CRS-native axis order, but morecantile
    # always outputs pointOfOrigin in (east, north) order for projected CRS.
    pyproj_crs = pyproj.CRS.from_epsg(tms.crs.to_epsg())
    crs_axes_north_first = pyproj_crs.axis_info[0].direction == "north"
    matrices = []
    for z in range(tms.minzoom, min(tms.maxzoom, max_zoom) + 1):
        m = tms.matrix(z)
        ox, oy = m.pointOfOrigin
        # Swap to CRS-native (north, east) order when the CRS has northing as its first axis.
        top_left_corner = f"{oy} {ox}" if crs_axes_north_first else f"{ox} {oy}"
        matrices.append({
            "id": m.id,
            "scale_denominator": f"{m.scaleDenominator:.6f}",
            "top_left_corner": top_left_corner,
            "tile_width": m.tileWidth,
            "tile_height": m.tileHeight,
            "matrix_width": m.matrixWidth,
            "matrix_height": m.matrixHeight,
        })
    return {"id": tms.id, "title": tms.title, "crs_uri": crs_uri, "matrices": matrices}


async def generate_tile(
    mda: Catalogue,
    layer: str,
    tile: TileCoord,
    duration: timedelta,
    *,
    time_str: str | None = None,
    fmt: str = "PNG",
    options: RenderOptions = DEFAULT_RENDER_OPTIONS,
    range_header: str | None = None,
    client_gone=None,
    if_none_match: str | None = None,
) -> Response:
    """Handle a WMTS GetTile request.

    `client_gone` is an async callable telling whether the client has closed the connection
    (e.g. ``request.is_disconnected``): a tile nobody waits for any more is not rendered.
    `if_none_match` is the If-None-Match header of the request: a client that already has the
    tile, as told by its ETag, gets a 304 without the image.
    """
    tms, error = validate_tile(tile, options.wmts_max_zoom)
    if error is not None:
        return error

    if options.force_webp:
        fmt = "WEBP"
    media_type = MEDIA_TYPES[fmt]
    ext = fmt.lower()

    try:
        start_dt, end_dt = parse_time_window(time_str, duration)
    except ValueError as exc:
        return ows_exception(str(exc), "InvalidParameterValue")

    bounds = tms.xy_bounds(morecantile.Tile(tile.x, tile.y, tile.z))
    bbox_list = [bounds.left, bounds.bottom, bounds.right, bounds.top]

    headers, assets, keys = await _resolve_assets(
        mda, layer, bbox_list, tms.crs.to_epsg(), start_dt, end_dt, options.interval_min,
    )
    timings.note("scenes", len(assets))

    if is_range_probe(range_header):
        return range_probe_response(bool(assets), media_type, headers)

    if not assets:
        return _no_scenes_response(fmt, media_type, headers, options.empty_no_content, if_none_match)

    copies = _TileCopies(layer, tile, ext, keys)
    existing = _existing_copy(copies, if_none_match, media_type, headers)
    if existing is not None:
        return existing

    try:
        async with render_slot(client_gone):
            image, filled_by = await _render_tile_image([a["filename"] for a in assets], tile, fmt)
    except RenderRefusedError as refused:
        return refused.response

    if image is None:
        return _empty_response(fmt, media_type, headers, options.empty_no_content)

    headers["ETag"] = copies.keep(image, filled_by)
    return Response(content=image, media_type=media_type, headers=headers)


def _existing_copy(copies: "_TileCopies", if_none_match: str | None, media_type: str, headers: dict) -> Response | None:
    """Answer with the copy of the tile the client has (a 304) or with the one on disk, if there is one."""
    held = _held_etag(if_none_match, copies.etags)
    if held:
        return Response(status_code=304, headers=headers | {"ETag": held})
    found = copies.find()
    if found is not None:
        timings.note("cache", "hit")
        image, etag = found
        return Response(content=image, media_type=media_type, headers=headers | {"ETag": etag})
    if copies.kept_on_disk:
        timings.note("cache", "miss")
    return None


# Keeps the disk cache within its size limit, one piece of work at a time: its bookkeeping is not
# made for several threads.
_CACHE_UPKEEP = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tile-cache-upkeep")


class _TileCopies:
    """The copies of one tile in the disk cache, and the ETags browsers know them by.

    A tile is kept under the scenes it was drawn from, which are the first of the scenes over
    it: `keys` holds the key of a tile filled by the newest scene, by the newest two, and so on,
    and last the key of a tile that all the scenes together leave gaps in (see `_assets_on_disk`).
    """

    def __init__(self, layer: str, tile: TileCoord, ext: str, keys: list[str]):
        """Set up for the tile of `layer` in the format `ext`, given the keys it can be kept under."""
        self._cache = TileCache(
            cache_dir=config.get("tile_cache_dir"),
            ttl_days=int(config.get("tile_cache_ttl_days")),
            max_size_mb=int(config.get("tile_cache_max_size_mb")),
        )
        self._address = (layer, tile.tms_id, tile.z, tile.y, tile.x)
        self._ext = ext
        self._keys = keys
        self.kept_on_disk = bool(config.get("tile_cache_dir"))

    @property
    def etags(self) -> list[str]:
        """The ETags of the copies the tile can have."""
        return [_etag(key, self._ext) for key in self._keys]

    def find(self) -> tuple[bytes, str] | None:
        """Return the copy on disk that is still good, with its ETag, if there is one."""
        for key in self._keys:
            image = self._cache.get(*self._address, key, self._ext)
            if image is not None:
                return image, _etag(key, self._ext)
        return None

    def keep(self, image: bytes, filled_by: int | None) -> str:
        """Keep `image`, which the first `filled_by` scenes fill (None: gaps are left), and return its ETag."""
        key = self._keys[filled_by - 1] if filled_by is not None else self._keys[-1]
        if self._cache.write(*self._address, key, self._ext, image):
            # Apart from the requests: measuring a large cache takes seconds, and nothing else would
            # be served meanwhile.
            _CACHE_UPKEEP.submit(self._cache.keep_within_limit, len(image), time.monotonic())
        return _etag(key, self._ext)


def _etag(key: str, ext: str) -> str:
    """Return the ETag of the tile kept under `key` in the format `ext`."""
    return f'"{key}-{ext}"'


def _held_etag(if_none_match: str | None, etags: list[str]) -> str | None:
    """Return the one of `etags` that the client says it has in its If-None-Match header, if any."""
    if not if_none_match:
        return None
    held = {etag.strip().removeprefix("W/") for etag in if_none_match.split(",")}
    return next((etag for etag in etags if etag in held), None)


def validate_tile(tile: TileCoord, max_zoom_cap: int):
    """Return (tms, None) if the tile is servable, else (None, an OWS error Response)."""
    tms = get_by_name(tile.tms_id)
    if tms is None:
        return None, ows_exception(f"TileMatrixSet {tile.tms_id!r} is not supported.", "InvalidParameterValue")
    max_zoom = min(tms.maxzoom, max_zoom_cap)
    if not (tms.minzoom <= tile.z <= max_zoom):
        return None, ows_exception(
            f"TileMatrix {tile.z} is out of range [{tms.minzoom}, {max_zoom}].", "TileOutOfRange",
        )
    matrix = tms.matrix(tile.z)
    if not (0 <= tile.y < matrix.matrixHeight and 0 <= tile.x < matrix.matrixWidth):
        return None, ows_exception(
            f"TileRow {tile.y} / TileCol {tile.x} is outside the {matrix.matrixHeight} rows by "
            f"{matrix.matrixWidth} columns of TileMatrix {tile.z}.", "TileOutOfRange",
        )
    return tms, None


def ows_exception(msg: str, code: str) -> Response:
    """Return an OWS Common 1.1.0 ExceptionReport response (400)."""
    content = TEMPLATES.get_template("ows_exception.xml.j2").render(msg=msg, code=code)
    return Response(content=content, media_type="text/xml", status_code=400)


async def _resolve_assets(
    mda: Catalogue, layer: str, bbox_list: list, src_srid: int, start_dt, end_dt, interval_min: int,
) -> tuple[dict, list, list[str]]:
    """Query the DB for live assets; return (headers, assets, keys).

    Always queries the DB so the cache keys reflect the current file set on disk — ensuring
    stale tiles are never served when data is added or removed. The caller uses the keys to
    look the tile up in the disk cache.
    """
    stepped = config.get("timestep_mode") == "stepped"
    with timings.stage("catalogue"):
        latest, assets = await asyncio.gather(
            mda.get_latest_time(layer),
            mda.get_map_assets(layer, bbox_list, start_dt, end_dt, src_srid=src_srid),
        )
    headers = {"Cache-Control": cache_control(latest, end_dt, interval_min, stepped=stepped)}
    assets, keys = _assets_on_disk(allowed_assets(assets))
    return headers, assets, keys


def _assets_on_disk(assets: list) -> tuple[list, list[str]]:
    """Keep the assets whose file is there, and key the cache on (filename, mtime_ns, size).

    Returns the assets kept and the cache keys a tile of them can be stored under. For each asset
    there is the key of a tile that the assets up to and including it fill: ``keys[n - 1]`` is
    the key of a tile without gaps drawn from the first `n` assets. Such a tile is thus kept when
    older scenes, hidden under them, come and go with the time window. The last key is the one of
    a tile that all the assets together leave gaps in: it changes with any change of the assets.

    Including disk state in the key prevents stale tiles when DB metadata lags behind disk
    cleanup (or in-place file rewrites): a file disappearing or being modified produces a
    new key, forcing a fresh render rather than serving a previously-cached composite.
    """
    kept = []
    keys = []
    digest = hashlib.sha1()  # noqa: S324
    for a in assets:
        try:
            st = os.stat(a["filename"])
        except FileNotFoundError:
            continue
        digest.update(f"{'||' if kept else ''}{a['filename']}|{st.st_mtime_ns}|{st.st_size}".encode())
        kept.append(a)
        keys.append(digest.copy().hexdigest()[:16])
    digest.update(b"||and no other")
    keys.append(digest.hexdigest()[:16])
    return kept, keys


def _no_scenes_response(
    fmt: str, media_type: str, headers: dict, empty_no_content: bool, if_none_match: str | None,
) -> Response:
    """Answer for a tile no scene is over: the empty tile, which has an ETag of its own."""
    headers = headers | {"ETag": _etag("empty", fmt.lower())}
    if _held_etag(if_none_match, [headers["ETag"]]):
        return Response(status_code=304, headers=headers)
    return _empty_response(fmt, media_type, headers, empty_no_content)


def _empty_response(fmt: str, media_type: str, headers: dict, empty_no_content: bool) -> Response:
    """Return a 204 or transparent-image response for tiles with no renderable data."""
    if empty_no_content:
        return Response(status_code=204, headers=headers)
    return Response(content=empty_image(_TILE_SIZE, _TILE_SIZE, fmt), media_type=media_type, headers=headers)


async def _render_tile_image(filepaths: list[str], tile: TileCoord, fmt: str) -> tuple[bytes | None, int | None]:
    """Composite granule tiles and encode to the requested format.

    Returns the image, None if all tiles are empty, and how many of the files fill it (see `_composite_tiles`).
    """
    result, filled_by = await _composite_tiles(filepaths, tile)
    if result is None:
        return None, filled_by
    return await encode_image(result, fmt), filled_by


async def _composite_tiles(filepaths: list[str], tile: TileCoord) -> "tuple[ImageData | None, int | None]":
    """Read and composite tiles from filepaths; the image is None if all are out-of-bounds.

    Also returns how many of the files, from the first, it takes to fill the tile: the image
    depends on those only. It is None when all the files together leave gaps in the tile.

    The files, newest first, are read `tile_read_batch_size` at a time, and reading stops once the
    tile has no gaps left: in a mosaic of several days most tiles are filled by the newest scenes.
    """
    images = []
    gaps = None
    filled_by = None
    batch_size = max(1, int(config.get("tile_read_batch_size")))

    for start in range(0, len(filepaths), batch_size):
        batch = filepaths[start:start + batch_size]
        aws = [_read_tile(fp, tile.tms_id, tile.x, tile.y, tile.z) for fp in batch]
        with timings.stage("read"):
            batch_images = await asyncio.gather(*aws)
        timings.note("read_scenes", start + len(batch))
        for img in batch_images:
            images.append(img)
            if img is not None:
                no_data = np.all(img.array.mask, axis=0)
                gaps = no_data if gaps is None else (gaps & no_data)
            if filled_by is None and gaps is not None and not np.any(gaps):
                filled_by = len(images)

        if filled_by is not None:
            break

    with timings.stage("composite"):
        return composite_images(images), filled_by


@alru_cache(maxsize=config.get("tile_cache_entries"), ttl=300)
async def _read_tile(fp: str, tms_id: str, x: int, y: int, z: int):
    """Async LRU-cached tile read with 5-min TTL; coalesces concurrent requests for the same tile."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(READ_POOL, _read_tile_sync, fp, tms_id, x, y, z)


def _read_tile_sync(fp: str, tms_id: str, x: int, y: int, z: int):
    """Read a 256×256 tile from a COG (runs in a thread).

    Returns None if the file is missing or the tile is outside the granule bounds.
    """
    tms = get_by_name(tms_id)

    def read(cog):
        try:
            return cog.tile(x, y, z, resampling_method="bilinear")
        except TileOutsideBounds:
            return None

    bounds = tuple(tms.xy_bounds(morecantile.Tile(x, y, z)))
    return read_cog(fp, tms.crs, bounds, _TILE_SIZE, _TILE_SIZE, read, tms=tms)
