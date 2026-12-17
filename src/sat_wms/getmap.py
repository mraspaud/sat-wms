"""GetMap request handler."""
import asyncio
import dataclasses
import functools
import math
from dataclasses import dataclass
from datetime import timedelta

import numpy as np
import pyproj
from async_lru import alru_cache
from fastapi import Response
from rasterio.crs import CRS
from rio_tiler.models import ImageData

from sat_wms import timings
from sat_wms.catalogue import Catalogue
from sat_wms.config import config, get_supported_crs
from sat_wms.map_tiles import map_from_tiles, plan_tiles
from sat_wms.rendering import (
    DEFAULT_RENDER_OPTIONS,
    MEDIA_TYPES,
    READ_POOL,
    RenderOptions,
    RenderRefusedError,
    allowed_assets,
    cache_control,
    empty_image,
    encode_image,
    ensure_wanted,
    format_from_params,
    is_range_probe,
    range_probe_response,
    read_cog,
    render_slot,
)
from sat_wms.time_utils import parse_time_window

# Pixels read from granules at once while compositing a map: about 8 bytes each for RGBA with
# its mask, so some 250 MB per request being rendered. Images of any size are still served: the
# scenes of a large one are simply read a few at a time (or one by one) instead of all together.
_READ_BUDGET_PIXELS = 32 * 1024 * 1024

# Reads up to this size are kept in the in-process cache (see ``tile_cache_entries``), which is
# what makes panning with tile-sized requests fast. Larger ones would pin up to hundreds of MB
# each for minutes, so they are read afresh.
_CACHEABLE_PIXELS = 1024 * 1024


class WmsRequestError(ValueError):
    """Raised for invalid or out-of-range WMS GetMap parameters."""

    def __init__(self, message: str, code: str | None = None):
        """Keep the optional WMS exception code next to the message."""
        super().__init__(message)
        self.code = code


@dataclass
class WmsParams:
    """Parsed WMS GetMap parameters."""

    layer_name: str
    bbox: tuple
    crs: str
    srid: int
    width: int
    height: int
    fmt: str = "PNG"


async def generate_map(
    mda: Catalogue, params: dict, duration: timedelta, *,
    options: RenderOptions = DEFAULT_RENDER_OPTIONS, range_header: str | None = None, client_gone=None,
) -> Response:
    """Handle a WMS GetMap request.

    `client_gone` is an async callable telling whether the client has closed the connection
    (e.g. ``request.is_disconnected``): rendering is skipped or abandoned once it has.
    """
    wms = parse_wms_params(params)
    if options.force_webp:
        wms = dataclasses.replace(wms, fmt="WEBP")
    try:
        start_dt, end_dt = parse_time_window(params.get("TIME"), duration)
    except ValueError as exc:
        raise WmsRequestError(str(exc)) from exc

    with timings.stage("catalogue"):
        latest, assets = await asyncio.gather(
            mda.get_latest_time(wms.layer_name),
            mda.get_map_assets(wms.layer_name, list(wms.bbox), start_dt, end_dt, src_srid=wms.srid),
        )
    assets = allowed_assets(assets)
    timings.note("scenes", len(assets))

    headers = {"Cache-Control": cache_control(latest, end_dt, options.interval_min,
                                              stepped=config.get("timestep_mode") == "stepped")}
    media_type = MEDIA_TYPES[wms.fmt]

    if is_range_probe(range_header):
        return range_probe_response(bool(assets), media_type, headers)

    if not assets and options.empty_no_content:
        return Response(status_code=204, headers=headers)

    plan = None
    if assets and config.get("getmap_from_tiles"):
        plan = plan_tiles(wms.bbox, wms.srid, wms.width, wms.height, options.wmts_max_zoom, assets)
    try:
        if plan is not None:
            # The tiles wait for the render slots they need themselves.
            result = await map_from_tiles(mda, wms.layer_name, plan, duration, time_str=params.get("TIME"),
                                          fmt=wms.fmt, options=options, client_gone=client_gone)
            timings.note("scenes", len(assets))
            image = await _encoded(result, wms)
        else:
            async with render_slot(client_gone):
                result = await _read_and_composite(assets, wms, client_gone) if assets else None
                image = await _encoded(result, wms)
    except RenderRefusedError as refused:
        return refused.response

    return Response(content=image, media_type=media_type, headers=headers)


async def _encoded(result: "ImageData | None", wms: "WmsParams") -> bytes:
    """Encode the image of a map, the empty image if there is none."""
    if result is None:
        # Off the event loop: a large empty image is not cheap either.
        return await asyncio.get_running_loop().run_in_executor(None, empty_image, wms.width, wms.height, wms.fmt)
    return await encode_image(result, wms.fmt)


def parse_wms_params(params: dict) -> WmsParams:
    """Parse and validate raw WMS query parameters.

    Raises:
        WmsRequestError: on missing, malformed, or out-of-range parameters.
    """
    try:
        layer_name = params["LAYERS"]
        crs = params["CRS"]
        srid = int(crs.split(":")[1])
    except (KeyError, ValueError, IndexError) as exc:
        raise WmsRequestError(f"Missing or malformed required parameter: {exc}") from exc
    if crs.upper() not in (supported.upper() for supported in get_supported_crs()):
        raise WmsRequestError("CRS is not one of the coordinate reference systems of this service.", code="InvalidCRS")
    crs = crs.upper()
    bbox = _parse_bbox(params)

    # WMS 1.3.0 uses CRS-defined axis order. Geographic CRS like EPSG:4326 are
    # lat/lon (latitude first), so BBOX arrives as (minlat, minlon, maxlat, maxlon).
    # Swap to (minlon, minlat, maxlon, maxlat) for consistent easting-first handling.
    if _is_geographic(crs):
        bbox = (bbox[1], bbox[0], bbox[3], bbox[2])

    try:
        width = int(params["WIDTH"])
        height = int(params["HEIGHT"])
    except (KeyError, ValueError) as exc:
        raise WmsRequestError(f"WIDTH and HEIGHT must be positive integers: {exc}") from exc

    max_pixels = int(config.get("max_map_pixels"))
    if width < 1 or height < 1:
        raise WmsRequestError("WIDTH and HEIGHT must be positive integers.")
    if width > max_pixels or height > max_pixels:
        raise WmsRequestError(f"WIDTH and HEIGHT must not exceed {max_pixels} pixels.")

    fmt = format_from_params(params)
    return WmsParams(layer_name=layer_name, bbox=bbox, crs=crs, srid=srid,
                     width=width, height=height, fmt=fmt)


def _parse_bbox(params: dict) -> tuple:
    """Parse BBOX into four finite numbers. Any extent is accepted, however wide."""
    try:
        bbox = tuple(float(v) for v in params["BBOX"].split(","))
    except (KeyError, ValueError) as exc:
        raise WmsRequestError(f"BBOX is missing or malformed: {exc}") from exc
    if len(bbox) != 4 or not all(map(math.isfinite, bbox)):  # noqa: PLR2004
        raise WmsRequestError("BBOX must be four finite numbers: minx,miny,maxx,maxy.")
    return bbox


@functools.lru_cache(maxsize=16)
def _is_geographic(crs: str) -> bool:
    """Return True if the CRS uses geographic (lat/lon) axis order (cached)."""
    authority, code = crs.split(":")
    return pyproj.CRS.from_authority(authority, code).is_geographic


async def _read_and_composite(assets, wms, client_gone=None):
    """Read each asset at its canvas sub-region size and composite in priority order.

    The assets are read a batch at a time, each batch within a pixel budget, and reading
    stops as soon as the canvas has no gaps left: memory use depends on the budget and the
    size of the image, not on how many scenes overlap the request.
    """
    canvas = None
    gaps = None
    dst_crs_obj = CRS.from_authority(*wms.crs.split(":"))
    read_scenes = 0

    for number, batch in enumerate(_read_batches(assets, wms)):
        if number:
            await ensure_wanted(client_gone)
        with timings.stage("read"):
            images = await asyncio.gather(*(_read(filename, sub_bbox, wms.crs, col_max - col_min, row_max - row_min)
                                            for filename, sub_bbox, col_min, row_min, col_max, row_max in batch))
        read_scenes += len(batch)
        timings.note("read_scenes", read_scenes)
        with timings.stage("composite"):
            for img, (_, _, col_min, row_min, col_max, row_max) in zip(images, batch, strict=True):
                if img is None:
                    continue
                if canvas is None:
                    canvas = np.zeros((img.array.shape[0], wms.height, wms.width), dtype=img.array.dtype)
                    gaps = np.ones((wms.height, wms.width), dtype=bool)
                _merge_sub(canvas, gaps, img, col_min, row_min, col_max, row_max)
        del images
        if gaps is not None and not np.any(gaps):
            break

    if canvas is None:
        return None
    full_mask = np.broadcast_to(gaps[np.newaxis, :, :], canvas.shape).copy()
    return ImageData(np.ma.MaskedArray(canvas, full_mask), bounds=wms.bbox, crs=dst_crs_obj)


def _read_batches(assets, wms):
    """Group the reads needed for the assets, in order, into batches of at most `_READ_BUDGET_PIXELS` pixels.

    Each read is (filename, sub_bbox, col_min, row_min, col_max, row_max). A read larger than
    the budget gets a batch of its own.
    """
    batch = []
    pixels = 0
    for asset in assets:
        region = _granule_pixel_region(asset["bbox"], asset["bbox_srid"], wms.bbox, wms.srid, wms.width, wms.height)
        if region is None:
            continue
        sub_bbox, col_min, row_min, col_max, row_max = region
        size = (col_max - col_min) * (row_max - row_min)
        if batch and pixels + size > _READ_BUDGET_PIXELS:
            yield batch
            batch, pixels = [], 0
        batch.append((asset["filename"], sub_bbox, col_min, row_min, col_max, row_max))
        pixels += size
    if batch:
        yield batch


def _read(fp: str, bbox: tuple, dst_crs: str, width: int, height: int):
    """Read a granule window, keeping it for reuse only when it is small enough to be worth the memory."""
    if width * height <= _CACHEABLE_PIXELS:
        return _read_one(fp, bbox, dst_crs, width, height)
    return _read_one_uncached(fp, bbox, dst_crs, width, height)


def _granule_pixel_region(granule_bbox, granule_srid, canvas_bbox, canvas_srid, width, height):
    """Return (sub_bbox, col_min, row_min, col_max, row_max) or None if no overlap.

    All bboxes are (minx, miny, maxx, maxy).
    """
    gminx, gminy, gmaxx, gmaxy = granule_bbox
    if granule_srid != canvas_srid:
        tx = _to_request_crs(granule_srid, canvas_srid)
        corners = [tx.transform(x, y) for x, y in ((gminx, gminy), (gminx, gmaxy), (gmaxx, gminy), (gmaxx, gmaxy))]
        gminx = min(c[0] for c in corners)
        gmaxx = max(c[0] for c in corners)
        gminy = min(c[1] for c in corners)
        gmaxy = max(c[1] for c in corners)
    cminx, cminy, cmaxx, cmaxy = canvas_bbox
    sub_minx, sub_miny = max(gminx, cminx), max(gminy, cminy)
    sub_maxx, sub_maxy = min(gmaxx, cmaxx), min(gmaxy, cmaxy)
    if sub_minx >= sub_maxx or sub_miny >= sub_maxy:
        return None
    dx, dy = cmaxx - cminx, cmaxy - cminy
    col_min = max(0, round((sub_minx - cminx) / dx * width))
    col_max = min(width, round((sub_maxx - cminx) / dx * width))
    row_min = max(0, round((cmaxy - sub_maxy) / dy * height))
    row_max = min(height, round((cmaxy - sub_miny) / dy * height))
    if col_min >= col_max or row_min >= row_max:
        return None
    return (sub_minx, sub_miny, sub_maxx, sub_maxy), col_min, row_min, col_max, row_max


@functools.lru_cache(maxsize=16)
def _to_request_crs(src_srid: int, dst_srid: int):
    """Return a cached pyproj Transformer between two SRIDs."""
    return pyproj.Transformer.from_crs(f"EPSG:{src_srid}", f"EPSG:{dst_srid}", always_xy=True)


@alru_cache(maxsize=config.get("tile_cache_entries"), ttl=300)
async def _read_one(fp: str, bbox: tuple, dst_crs: str, width: int, height: int):
    """Async LRU-cached granule read with 5-min TTL; coalesces concurrent requests."""
    return await _read_one_uncached(fp, bbox, dst_crs, width, height)


async def _read_one_uncached(fp: str, bbox: tuple, dst_crs: str, width: int, height: int):
    """Granule read off the event loop."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(READ_POOL, _read_one_sync, fp, bbox, dst_crs, width, height)


def _read_one_sync(fp: str, bbox: tuple, dst_crs: str, width: int, height: int):
    """Read a GeoTIFF window into an ImageData (runs in a thread). Returns None if file is missing."""
    dst = CRS.from_authority(*dst_crs.split(":"))
    return read_cog(fp, dst, bbox, width, height, lambda cog: cog.part(
        bbox, bounds_crs=dst, dst_crs=dst, width=width, height=height, resampling_method="bilinear",
    ))


def _merge_sub(canvas, gaps, img, col_min, row_min, col_max, row_max):
    """Paste img into the sub-region of canvas defined by pixel coords, respecting gaps."""
    sub_canvas = canvas[:, row_min:row_max, col_min:col_max]
    sub_gaps = gaps[row_min:row_max, col_min:col_max]
    has_data = ~np.all(img.array.mask, axis=0)
    fill = sub_gaps & has_data
    if np.any(fill):
        sub_canvas[:, fill] = img.array.data[:, fill]
        sub_gaps[fill] = False
