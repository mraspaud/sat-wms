"""Shared tile-rendering infrastructure (thread pool, semaphore, image helpers)."""
import asyncio
import contextlib
import functools
import logging
import os
import struct
import threading
import warnings
import zlib
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime

import numpy as np
from fastapi import Response
from rio_tiler.models import ImageData

from sat_wms import timings
from sat_wms.config import config, get_data_roots
from sat_wms.time_utils import floor_dt, parse_interval_min

# GDAL performance hints for Cloud-Optimized GeoTIFFs.
os.environ.setdefault("GDAL_CACHEMAX", "1024")                      # tile cache (MB) — doubled for large SAR COGs
os.environ.setdefault("GDAL_DISABLE_READDIR_ON_OPEN", "EMPTY_DIR")  # skip dir listing on open
os.environ.setdefault("VSI_CACHE", "TRUE")                          # cache range-request headers
os.environ.setdefault("VSI_CACHE_SIZE", "50000000")                 # 50 MB VSI header cache
os.environ.setdefault("GDAL_INGESTED_BYTES_AT_OPEN", "32768")       # pre-fetch 32 kB COG header in one request
os.environ.setdefault("GDAL_NUM_THREADS", "ALL_CPUS")               # multi-threaded decompression
os.environ.setdefault("GDAL_BAND_BLOCK_CACHE", "HASHSET")           # faster for sparse COG reads

# JPEG-compressed COGs store NoData=0, but JPEG's lossy compression can produce
# pixels with value exactly 0 in valid data areas.  GDAL bumps these 0→1 during
# warping, which is visually imperceptible for uint8 RGB but very noisy in logs.
warnings.filterwarnings("ignore", ".*has been changed.*to avoid being treated as NoData")

# I/O-bound COG reads benefit from more threads than CPU cores.
READ_POOL = ThreadPoolExecutor(max_workers=os.cpu_count() * 4)

# Limit concurrent renders to prevent READ_POOL starvation under high load.
RENDER_SEM = asyncio.Semaphore(os.cpu_count())

# Requests currently waiting for a render slot.
_waiting = 0


class RenderRefusedError(Exception):
    """A request is not going to be rendered; `response` is what to answer instead."""

    status_code = 500
    headers: dict = {}

    @property
    def response(self) -> Response:
        """The response that tells the client (or the access log) why nothing was rendered."""
        return Response(status_code=self.status_code, headers=dict(self.headers))


class ClientGoneError(RenderRefusedError):
    """The client closed the connection: nobody is waiting for the image any more."""

    status_code = 499  # "client closed request", as nginx logs it


class ServerBusyError(RenderRefusedError):
    """Too many requests are already waiting for a render slot."""

    status_code = 503
    headers = {"Retry-After": "1", "Cache-Control": "no-store"}


async def ensure_wanted(client_gone) -> None:
    """Raise ClientGoneError if `client_gone` (an async callable, or None for "cannot tell") says the client left."""
    if client_gone is not None and await client_gone():
        raise ClientGoneError


@contextlib.asynccontextmanager
async def render_slot(client_gone=None):
    """Wait for one of the render slots, and hold it for the duration of the block.

    Map clients cancel the requests they no longer need when the view moves, and close the
    connection. A request whose client has left by the time a slot is free is dropped
    (ClientGoneError) instead of rendered. When `max_waiting_renders` requests are already
    waiting, the request is turned away at once (ServerBusyError) rather than queued.
    """
    global _waiting  # noqa: PLW0603
    limit = int(config.get("max_waiting_renders") or 0)
    if limit and RENDER_SEM.locked() and _waiting >= limit:
        raise ServerBusyError
    _waiting += 1
    try:
        with timings.stage("wait"):
            await RENDER_SEM.acquire()
    finally:
        _waiting -= 1
    try:
        await ensure_wanted(client_gone)
        yield
    finally:
        RENDER_SEM.release()


TILE_FORMATS: dict[str, str] = {"image/png": "PNG", "image/webp": "WEBP"}
MEDIA_TYPES: dict[str, str] = {"PNG": "image/png", "WEBP": "image/webp"}


@dataclass(frozen=True)
class RenderOptions:
    """Server-side rendering knobs sourced from config, threaded into the render entry points.

    Bundled so handlers read config once (``from_config``) and pass a single object instead
    of repeating the same four arguments. ``wmts_max_zoom`` is only meaningful for tiles.
    """

    interval_min: int = 10
    force_webp: bool = False
    empty_no_content: bool = False
    wmts_max_zoom: int = 9

    @classmethod
    def from_config(cls) -> "RenderOptions":
        """Build options from the live application config (reads each key once)."""
        return cls(
            interval_min=parse_interval_min(config.get("granule_interval")),
            force_webp=bool(config.get("force_webp")),
            empty_no_content=bool(config.get("empty_no_content")),
            wmts_max_zoom=int(config.get("wmts_max_zoom")),
        )


# Shared immutable default so render entry points avoid a call in their argument defaults.
DEFAULT_RENDER_OPTIONS = RenderOptions()


# The formats a GetFeatureInfo answer can be asked in, the first one being the default, and the
# extension that stands for each in the REST address of a tile's feature info.
INFO_EXTENSIONS = {"json": "application/json", "html": "text/html", "txt": "text/plain"}
INFO_FORMATS = tuple(INFO_EXTENSIONS.values())


def format_from_params(params: dict) -> str:
    """Resolve the requested image FORMAT to an internal format name, defaulting to PNG."""
    return TILE_FORMATS.get((params.get("FORMAT") or "").lower(), "PNG")


def is_range_probe(range_header: str | None) -> bool:
    """Return True for the ``bytes=0-0`` presence probe some clients send before fetching."""
    if range_header is None:
        return False
    return range_header.replace(" ", "").lower() == "bytes=0-0"


def range_probe_response(data_available: bool, media_type: str, headers: dict | None = None) -> Response:
    """Answer a ``bytes=0-0`` probe without rendering: 206 if data is available, else 204.

    ``data_available`` is the probe's answer (does an image exist for this bbox/time?),
    not a behaviour switch. The 206 carries a single dummy byte so the range is
    satisfiable; the client only needs the status to decide whether to fetch the image.
    """
    if not data_available:
        return Response(status_code=204, headers=headers)
    probe_headers = {"Accept-Ranges": "bytes", "Content-Range": "bytes 0-0/*"}
    if headers:
        probe_headers = {**headers, **probe_headers}
    return Response(content=b"\x00", status_code=206, media_type=media_type, headers=probe_headers)


def allowed_assets(assets: list) -> list:
    """Keep the assets whose file lies under one of the configured data directories.

    The catalogue is filled from messages the server cannot vouch for, so with ``data_roots``
    set, entries pointing anywhere else (other local files, links leading out, remote URLs)
    are left out and reported. Without ``data_roots`` every asset is kept.
    """
    roots = [os.path.realpath(root) for root in get_data_roots()]
    if not roots:
        return assets
    kept = []
    for asset in assets:
        if _is_under(asset["filename"], roots):
            kept.append(asset)
        else:
            logging.getLogger(__name__).warning("Outside the data roots, skipping: %r", asset["filename"])
    return kept


def _is_under(filename: str, roots: list[str]) -> bool:
    if not os.path.isabs(filename):
        return False
    resolved = os.path.realpath(filename)
    return any(os.path.commonpath([resolved, root]) == root for root in roots)


def read_cog(fp: str, dst_crs, bounds, width: int, height: int, read, *, tms=None):
    """Open a scene and read a grid of it, returning None if the file is missing on disk.

    The grid is `width` × `height` pixels over `bounds` (left, bottom, right, top) in `dst_crs`.
    A scene with a CRS is read by `read(cog)`, the caller's way of reading that grid from a
    COGReader (e.g. ``cog.part(...)`` or ``cog.tile(...)``), which may itself return None for
    out-of-bounds reads; when `tms` is given it is forwarded to COGReader. A scene georeferenced
    by ground control points (e.g. a SAR granule in satellite projection) is warped onto the grid.

    Imports are local so this stays cheap to import and so the thread-pool callers
    (and test monkeypatches of rasterio/rio_tiler) resolve the real objects at call time.
    """
    import rasterio  # noqa: PLC0415
    from rio_tiler.io import COGReader  # noqa: PLC0415

    try:
        with rasterio.Env(), rasterio.open(fp) as src:
            if src.gcps[0]:
                return _warp_gcp_scene(fp, src, dst_crs, bounds, width, height)
            reader_kwargs = {"tms": tms} if tms is not None else {}
            with COGReader(fp, dataset=src, **reader_kwargs) as cog:
                return read(cog)
    except (OSError, rasterio.errors.RasterioIOError):
        logging.getLogger(__name__).warning("File not found, skipping: %s", fp)
        return None


# A scene may be read at an overview whose pixels are at most this much larger than the pixels asked for.
_OVERVIEW_TOLERANCE = 1.1


def _warp_gcp_scene(fp: str, src, dst_crs, bounds, width: int, height: int):
    """Warp the part of a scene that is georeferenced by ground control points onto a grid, in one step.

    `src` is the opened scene. It is read at the overview that fits the pixel size of the grid,
    only where the grid lies, and warped once: a warped view of the whole scene would let GDAL
    pick the overview too, but takes several times longer.

    The scene is placed by a thin plate spline through its control points as they lie in
    `dst_crs` (see `_PixelFinder`), which is found once for a scene. The warp itself goes through
    a few points of that spline around the grid, so that it does not cost more for a scene with
    hundreds of control points.
    Returns None when the grid is outside the scene.
    """
    import rasterio  # noqa: PLC0415
    from affine import Affine  # noqa: PLC0415
    from rasterio.control import GroundControlPoint  # noqa: PLC0415
    from rasterio.enums import Resampling  # noqa: PLC0415
    from rasterio.warp import reproject  # noqa: PLC0415

    left, bottom, right, top = bounds
    finder = _pixel_finder(fp, src, dst_crs)
    if finder is None or finder.right < left or finder.left > right or finder.top < bottom or finder.bottom > top:
        return None

    pixel_size = max((right - left) / width, (top - bottom) / height)
    level = _overview_level(src, finder.pixel_size, pixel_size)
    grid = Affine((right - left) / width, 0, left, 0, -(top - bottom) / height, top)
    full_width = src.width
    with contextlib.ExitStack() as stack:
        if level is not None:
            src = stack.enter_context(rasterio.open(fp, overview_level=level))
        shrink = src.width / full_width
        # Where the scene and the grid meet, with a little around it.
        margin = _WINDOW_MARGIN * pixel_size
        xs, ys = np.meshgrid(
            np.linspace(max(left, finder.left) - margin, min(right, finder.right) + margin, _WARP_POINTS),
            np.linspace(max(bottom, finder.bottom) - margin, min(top, finder.top) + margin, _WARP_POINTS))
        xs, ys = xs.ravel(), ys.ravel()
        cols, rows = (finder(xs, ys) * shrink).T
        first_row = max(int(np.floor(rows.min())) - _WINDOW_MARGIN, 0)
        last_row = min(int(np.ceil(rows.max())) + _WINDOW_MARGIN, src.height)
        first_col = max(int(np.floor(cols.min())) - _WINDOW_MARGIN, 0)
        last_col = min(int(np.ceil(cols.max())) + _WINDOW_MARGIN, src.width)
        if first_row >= last_row or first_col >= last_col:
            return None
        part = ((first_row, last_row), (first_col, last_col))
        has_data = src.dataset_mask(window=part)[np.newaxis].astype(src.dtypes[0])
        pixels = np.concatenate([src.read(window=part), has_data])
        around = [GroundControlPoint(row=float(row - first_row), col=float(col - first_col), x=float(x), y=float(y))
                  for row, col, x, y in zip(rows, cols, xs, ys, strict=True)]
        warped = np.zeros((src.count + 1, height, width), dtype=src.dtypes[0])
        # SRC_METHOD asks GDAL for a spline through the points; without it, it fits a polynomial.
        reproject(pixels, warped, gcps=around, src_crs=dst_crs, SRC_METHOD="GCP_TPS", src_alpha=src.count + 1,
                  dst_transform=grid, dst_crs=dst_crs, dst_alpha=src.count + 1, resampling=Resampling.bilinear)
    no_data = warped[-1] == 0
    if no_data.all():
        return None
    mask = np.broadcast_to(no_data, warped[:-1].shape)
    return ImageData(np.ma.MaskedArray(warped[:-1], mask=mask.copy()), crs=dst_crs, bounds=(left, bottom, right, top))


# Pixels read around the part of a scene that lies under a grid, for the resampling at its edges.
_WINDOW_MARGIN = 4

# Points of the spline of a scene, along each side of where it meets a grid, that the warp goes through.
_WARP_POINTS = 13

# Scenes whose spline is kept: finding it for hundreds of control points takes a few milliseconds.
_PIXEL_FINDERS: OrderedDict = OrderedDict()
_PIXEL_FINDERS_KEPT = 1024
_PIXEL_FINDERS_LOCK = threading.Lock()


def _pixel_finder(fp: str, src, dst_crs):
    """Return the `_PixelFinder` of the opened scene `src` in `dst_crs`, None if no control point lies in it."""
    key = (fp, str(dst_crs))
    with _PIXEL_FINDERS_LOCK:
        if key in _PIXEL_FINDERS:
            _PIXEL_FINDERS.move_to_end(key)
            return _PIXEL_FINDERS[key]
    from rasterio.warp import transform as transform_points  # noqa: PLC0415

    gcps, gcp_crs = src.gcps
    xs, ys = transform_points(gcp_crs, dst_crs, [gcp.x for gcp in gcps], [gcp.y for gcp in gcps])
    xs, ys = np.asarray(xs), np.asarray(ys)
    usable = np.isfinite(xs) & np.isfinite(ys)
    pixels = np.array([(gcp.col, gcp.row) for gcp in gcps], dtype=float)[usable]
    finder = _PixelFinder(xs[usable], ys[usable], pixels) if usable.sum() >= 3 else None
    with _PIXEL_FINDERS_LOCK:
        _PIXEL_FINDERS[key] = finder
        while len(_PIXEL_FINDERS) > _PIXEL_FINDERS_KEPT:
            _PIXEL_FINDERS.popitem(last=False)
    return finder


class _PixelFinder:
    """Where in a scene a place is: a thin plate spline through the control points of the scene.

    The points are taken as they lie in the projection asked for. In longitude and latitude a
    scene across the antimeridian has points at both ends of the range of longitudes, and near
    the pole longitudes say little about distances: a spline through those bends the scene.
    """

    def __init__(self, xs, ys, pixels):
        """Find the spline that gives `pixels`, as (column, row), at the places `xs`, `ys`."""
        self.left, self.right, self.bottom, self.top = xs.min(), xs.max(), ys.min(), ys.max()
        self._centre = np.array([xs.mean(), ys.mean()])
        self._scale = max(self.right - self.left, self.top - self.bottom, 1.0)
        self._places = (np.column_stack([xs, ys]) - self._centre) / self._scale
        count = len(xs)
        system = np.zeros((count + 3, count + 3))
        system[:count, :count] = self._bending(self._places)
        system[:count, count] = system[count, :count] = 1
        system[:count, count + 1:] = self._places
        system[count + 1:, :count] = self._places.T
        targets = np.zeros((count + 3, 2))
        targets[:count] = pixels
        self._weights = np.linalg.lstsq(system, targets, rcond=None)[0]
        self.pixel_size = _scene_pixel_size(pixels, xs, ys)

    def _bending(self, places):
        """The thin plate kernel between `places` and the control points."""
        squared = ((places[:, np.newaxis, :] - self._places[np.newaxis, :, :]) ** 2).sum(axis=-1)
        with np.errstate(divide="ignore", invalid="ignore"):
            return np.where(squared > 0, 0.5 * squared * np.log(squared), 0.0)

    def __call__(self, xs, ys):
        """Return the (column, row) in the scene of each of the places `xs`, `ys`."""
        places = (np.column_stack([xs, ys]) - self._centre) / self._scale
        count = len(self._places)
        return (self._bending(places) @ self._weights[:count] + self._weights[count]
                + places @ self._weights[count + 1:])


def _scene_pixel_size(pixels, xs, ys) -> float:
    """Estimate the size of the pixels of a scene whose `pixels`, as (column, row), lie at the places `xs`, `ys`."""
    steps = np.hypot(*np.diff(pixels, axis=0).T)
    distances = np.hypot(np.diff(xs), np.diff(ys))
    usable = (steps > 0) & np.isfinite(distances)
    if not usable.any():
        return 0.0
    return float(np.median(distances[usable] / steps[usable]))


def _overview_level(src, scene_pixel_size: float, pixel_size: float) -> int | None:
    """Pick the coarsest overview of `src` whose pixels are not larger than the pixels asked for, None for full size."""
    level = None
    for number, factor in enumerate(src.overviews(1)):
        if scene_pixel_size * factor <= pixel_size * _OVERVIEW_TOLERANCE:
            level = number
    return level


async def encode_image(image_data: ImageData, fmt: str) -> bytes:
    """Encode an ImageData to bytes in `fmt`, off the event loop.

    PNG uses zlevel=1 (fast) since these tiles are re-encoded on every cache miss.
    """
    render_kwargs = {"img_format": fmt} if fmt != "PNG" else {"img_format": "PNG", "zlevel": 1}
    loop = asyncio.get_running_loop()
    with timings.stage("encode"):
        return await loop.run_in_executor(None, functools.partial(image_data.render, **render_kwargs))


@functools.lru_cache(maxsize=32)
def empty_image(width: int, height: int, img_format: str) -> bytes:
    """Return a fully transparent image in the requested format; it is made once and kept."""
    if img_format == "PNG":
        return _empty_png(width, height)
    mask = np.ones((1, height, width), dtype=bool)
    data = np.ma.MaskedArray(np.zeros((1, height, width), dtype=np.uint8), mask)
    return ImageData(data).render(img_format=img_format)


def _empty_png(width: int, height: int) -> bytes:
    """Return a fully transparent RGBA PNG using stdlib only."""
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
    raw = b"\x00" * (height * (width * 4 + 1))
    idat = chunk(b"IDAT", zlib.compress(raw, 1))
    iend = chunk(b"IEND", b"")
    return b"\x89PNG\r\n\x1a\n" + ihdr + idat + iend


def cache_control(latest: datetime | None, end_dt: datetime, interval_min: int, stepped: bool = False) -> str:
    """Return an appropriate Cache-Control header value.

    Works correctly whether `latest` is tz-aware or tz-naive (the DB schema stores
    ``timestamp without time zone``, so psycopg3 returns tz-naive datetimes).
    """
    if latest is None:
        return "public, max-age=86400, immutable"
    # Normalise: strip tz info from both sides so the comparison is always apples-to-apples.
    latest_naive = latest.replace(tzinfo=None)
    end_dt_naive = end_dt.replace(tzinfo=None)
    is_latest = floor_dt(latest_naive, interval_min) == floor_dt(end_dt_naive, interval_min)
    if is_latest:
        return "public, max-age=60, stale-while-revalidate=60"
    if stepped:
        return "public, max-age=300"
    return "public, max-age=86400, immutable"


def composite_images(images: list[ImageData | None]) -> ImageData | None:
    """Composite images in priority order onto a pre-allocated canvas.

    None entries (out-of-bounds reads) are skipped.  Uses in-place updates
    instead of allocating a new array per merge step.
    """
    canvas = None
    gaps = None
    bounds = crs = None

    for img in images:
        if img is None:
            continue
        if canvas is None:
            canvas = img.array.data.copy()
            gaps = np.all(img.array.mask, axis=0)
            bounds, crs = img.bounds, img.crs
            continue
        if not np.any(gaps):
            break
        has_data = ~np.all(img.array.mask, axis=0)
        fill = gaps & has_data
        if np.any(fill):
            canvas[:, fill] = img.array.data[:, fill]
            gaps[fill] = False

    if canvas is None:
        return None
    full_mask = np.broadcast_to(gaps[np.newaxis, :, :], canvas.shape).copy()
    return ImageData(np.ma.MaskedArray(canvas, full_mask), bounds=bounds, crs=crs)
