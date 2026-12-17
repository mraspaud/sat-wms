"""Maps put together from the tiles of the tile service.

A map in a projection that has a tile grid, at a resolution close to one of the zoom levels of
the grid, can be made of tiles instead of being read from the scenes: tiles that are in the tile
cache cost next to nothing, and those that are not are drawn once and kept, for later maps and
for the tile service alike.
"""
import asyncio
import dataclasses
import math
from dataclasses import dataclass
from datetime import timedelta

import morecantile
import numpy as np
from rasterio.enums import ColorInterp
from rasterio.io import MemoryFile
from rio_tiler.models import ImageData

from sat_wms import timings
from sat_wms.catalogue import Catalogue
from sat_wms.projections import transformer
from sat_wms.rendering import RenderOptions, RenderRefusedError
from sat_wms.tms_registry import get_by_epsg
from sat_wms.wmts import TileCoord, generate_tile

_TILE_SIZE = 256

# How far the pixels of a map may be from those of the tiles it is made of, as a ratio of their
# sizes. Between two zoom levels the closest one is never further than this.
_MAX_STRETCH = math.sqrt(2) * 1.01

# Tiles of one map fetched at the same time: a large map does not fill the render queue by itself.
_TILES_AT_ONCE = 8


class TileRefusedError(RenderRefusedError):
    """A tile of the map was not served: the map is answered the way the tile was."""

    def __init__(self, response):
        """Keep the answer the tile got."""
        super().__init__()
        self._response = response

    @property
    def response(self):
        """The answer the tile got."""
        return self._response


@dataclass(frozen=True)
class TilePlan:
    """How a map is made of tiles: the grid and zoom level, and the pixel of the grid under each pixel of the map.

    `columns` holds, for each column of the map, the column of the grid at this zoom level that
    lies under its centre, and `rows` the same for the rows. They count from the first tile.
    """

    grid: morecantile.TileMatrixSet
    zoom: int
    columns: np.ndarray
    rows: np.ndarray

    def tiles(self):
        """List the tiles the map is made of, as (column, row), leaving out those the grid does not have."""
        matrix = self.grid.matrix(self.zoom)
        tile_columns = [column for column in np.unique(self.columns // _TILE_SIZE) if 0 <= column < matrix.matrixWidth]
        tile_rows = [row for row in np.unique(self.rows // _TILE_SIZE) if 0 <= row < matrix.matrixHeight]
        return [(int(column), int(row)) for row in tile_rows for column in tile_columns]


def plan_tiles(bbox, srid: int, width: int, height: int, max_zoom: int, assets=()) -> TilePlan | None:
    """Plan a map of `width` × `height` pixels over `bbox` from tiles, None if tiles do not suit it.

    They do not when the projection has no tile grid, when no zoom level up to `max_zoom` has
    pixels close enough to those of the map (finer maps than the deepest tiles are read from the
    scenes), or when the map and one of its scenes, `assets`, both reach beyond the grid: tiles
    would leave out what the scene shows there.
    """
    grid = get_by_epsg(srid)
    if grid is None or not (_inside(grid, bbox, srid, srid) or all(
            _inside(grid, asset["bbox"], asset["bbox_srid"], srid) for asset in assets)):
        return None
    minx, miny, maxx, maxy = bbox
    pixel_width, pixel_height = (maxx - minx) / width, (maxy - miny) / height
    if pixel_width <= 0 or pixel_height <= 0:
        return None
    zooms = range(grid.minzoom, min(grid.maxzoom, max_zoom) + 1)
    zoom = min(zooms, key=lambda level: abs(math.log(grid.matrix(level).cellSize / pixel_width)))
    cell = grid.matrix(zoom).cellSize
    if not all(1 / _MAX_STRETCH <= cell / size <= _MAX_STRETCH for size in (pixel_width, pixel_height)):
        return None
    first_tile = grid.xy_bounds(morecantile.Tile(0, 0, zoom))
    centres_x = minx + (np.arange(width) + 0.5) * pixel_width
    centres_y = maxy - (np.arange(height) + 0.5) * pixel_height
    return TilePlan(grid=grid, zoom=zoom,
                    columns=np.floor((centres_x - first_tile.left) / cell).astype(np.int64),
                    rows=np.floor((first_tile.top - centres_y) / cell).astype(np.int64))


def _inside(grid: morecantile.TileMatrixSet, box, box_srid: int, srid: int) -> bool:
    """Tell whether `box`, of the projection `box_srid`, lies within the extent of `grid`, of the projection `srid`."""
    minx, miny, maxx, maxy = box
    xs = np.array([minx, (minx + maxx) / 2, maxx, maxx, maxx, (minx + maxx) / 2, minx, minx], dtype=float)
    ys = np.array([miny, miny, miny, (miny + maxy) / 2, maxy, maxy, maxy, (miny + maxy) / 2], dtype=float)
    if box_srid != srid:
        xs, ys = transformer(f"EPSG:{box_srid}", f"EPSG:{srid}").transform(xs, ys)
    extent = grid.xy_bbox
    return bool(np.all((xs >= extent.left) & (xs <= extent.right) & (ys >= extent.bottom) & (ys <= extent.top)))


async def map_from_tiles(
    mda: Catalogue, layer: str, plan: TilePlan, duration: timedelta, *,
    time_str: str | None, fmt: str, options: RenderOptions, client_gone=None,
) -> ImageData | None:
    """Put the map of `plan` together from the tiles of `layer`, None if none of them has data.

    The tiles are asked of the tile service, which takes them from the tile cache or draws and
    keeps them. Raises TileRefusedError when one of them is not served.
    """
    tile_options = dataclasses.replace(options, empty_no_content=True)
    at_once = asyncio.Semaphore(_TILES_AT_ONCE)

    async def fetch(column, row):
        async with at_once:
            response = await generate_tile(
                mda, layer, TileCoord(plan.grid.id, plan.zoom, row, column), duration,
                time_str=time_str, fmt=fmt, options=tile_options, client_gone=client_gone)
        if response.status_code == 204:
            return None
        if response.status_code != 200:
            raise TileRefusedError(response)
        return response.body

    tiles = plan.tiles()
    timings.note("zoom", plan.zoom)
    timings.note("tiles", len(tiles))
    with timings.stage("tile_fetch"):
        images = await asyncio.gather(*(fetch(column, row) for column, row in tiles))
    with timings.stage("stitch"):
        return await asyncio.get_running_loop().run_in_executor(None, _stitch, plan, tiles, images)


def _stitch(plan: TilePlan, tiles: list, images: list) -> ImageData | None:
    """Fill the map with the pixels of its tiles; `images` are the encoded tiles, None for those without data."""
    height, width = len(plan.rows), len(plan.columns)
    data = None
    no_data = np.ones((height, width), dtype=bool)
    for (column, row), image in zip(tiles, images, strict=True):
        if image is None:
            continue
        bands, opaque = _decoded(image)
        if data is None:
            data = np.zeros((bands.shape[0], height, width), dtype=bands.dtype)
        first_x, last_x = np.searchsorted(plan.columns, [column * _TILE_SIZE, (column + 1) * _TILE_SIZE])
        first_y, last_y = np.searchsorted(plan.rows, [row * _TILE_SIZE, (row + 1) * _TILE_SIZE])
        in_tile_x = plan.columns[first_x:last_x] - column * _TILE_SIZE
        in_tile_y = plan.rows[first_y:last_y] - row * _TILE_SIZE
        data[:, first_y:last_y, first_x:last_x] = bands[:, in_tile_y][:, :, in_tile_x]
        no_data[first_y:last_y, first_x:last_x] = ~opaque[in_tile_y][:, in_tile_x]
    if data is None or no_data.all():
        return None
    return ImageData(np.ma.MaskedArray(data, mask=np.broadcast_to(no_data, data.shape).copy()))


def _decoded(image: bytes):
    """Decode a tile into its bands and where it is opaque."""
    with MemoryFile(image) as memory, memory.open() as dataset:
        bands = dataset.read()
        has_alpha = dataset.colorinterp[-1] == ColorInterp.alpha
    if has_alpha:
        return bands[:-1], bands[-1] > 0
    return bands, np.ones(bands.shape[1:], dtype=bool)
