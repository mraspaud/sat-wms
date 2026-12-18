# sat-wms

OGC WMS 1.3.0 and WMTS 1.0.0 server for time-based EO satellite data, backed by PostGIS, MongoDB or CSV.

Serves `GetCapabilities`, `GetMap` (WMS), and `GetTile` (WMTS) requests over a `public.products_viirs` PostGIS table. `GetMap`/`GetTile` composite Cloud-Optimized GeoTIFFs (COGs) newest-first into a single PNG or WebP tile.

## Requirements

- Python 3.13+
- [uv](https://docs.astral.sh/uv/)
- PostgreSQL 14+ with the PostGIS extension (production)

## Installation

```bash
git clone <repo-url>
cd sat-wms
uv sync --all-groups
```

## Database setup

Apply the schema to an existing PostGIS-enabled database:

```bash
psql "$DATABASE_URL" -f data/schema.sql
```

The schema creates one table:

```sql
CREATE TABLE public.products_viirs (
    id            integer PRIMARY KEY,
    filename      varchar,   -- path or URI to the COG file
    product_name  varchar,   -- layer name exposed in GetCapabilities
    time          timestamp, -- granule timestamp (UTC)
    geom          geometry   -- footprint in any SRID
);
```

The footprints of a layer are compared in the projection (SRID) they are stored in. Keep one
projection per layer: if a layer has footprints in several, only those in the projection of its
newest granule are served, and a warning in the log says so.

## Running

### Without a database — CSV mode

The app can run entirely without PostGIS by pointing it at a CSV catalogue file. This is useful for local development or when data lives on a shared filesystem.

**Step 1 — build the catalogue.** Use `scripts/make_csv.py` with a [trollsift](https://trollsift.readthedocs.io/) filename pattern that extracts `start_time` and `product_name` from your GeoTIFF filenames:

```bash
uv run --group scripts python scripts/make_csv.py \
  '{start_time:%Y%m%d_%H%M}_{satellite}_{scene}_{srid}_{resolution}_{product_name}.tif' \
  /data/viirs/*.tif \
  --output catalogue.csv
```

The script reads the CRS and bounding box directly from each file, so no manual metadata is needed.

```
# Custom key names if your pattern uses different names
uv run --group scripts python scripts/make_csv.py \
  '{time:%Y%m%d_%H%M}_{name}.tif' /data/*.tif \
  --time-key time --product-key name \
  --output catalogue.csv
```

**Step 2 — start the server:**

```bash
SAT_WMS_DATABASE_URL=catalogue.csv uv run fastapi dev main.py
```

### With MongoDB

Set the database URL to a `mongodb://` (or `mongodb+srv://`) URL that names the database:

```bash
SAT_WMS_DATABASE_URL=mongodb://localhost:27017/satellite \
SAT_WMS_MONGODB_COLLECTION=products \
uv run fastapi dev main.py
```

The collection holds one document per product file, as recorded from the posttroll messages that
trollflow2 publishes (for example with [pytroll-db](https://github.com/pytroll/pytroll-db)). The
server reads these fields and ignores the rest:

```json
{
  "uri": "/data/20261209_161417-RS02-ScanSARWide-sar-ice-log.tiff",
  "productname": "sar-ice-log",
  "start_time": "2026-12-09T16:14:17.418Z",
  "footprint": {
    "crs": "EPSG:3575",
    "minx": 53000.0, "miny": -3180000.0, "maxx": 640000.0, "maxy": -2580000.0,
    "geometry": "POLYGON((...))"
  }
}
```

- `productname` is the layer name and `start_time` (a date, in UTC) the granule time.
- `uri` is opened as a local path when it is a plain path, `file://` or `ssh://host/path` (the form
  pytroll-db records); other schemes such as `s3://` are passed on unchanged.
- `footprint` is the outline of the data, precomputed in the projection its `crs` names: its
  bounds as numbers and its shape as WKT. The server takes the projection of a layer from its
  documents, so a layer over the Arctic can have its footprints in EPSG:3575 and one over
  Antarctica in EPSG:3031. Keep one projection per layer: if a layer has footprints in
  several, only those in the projection of its newest scene are served, and a warning in the
  log says so. Documents without a footprint or without `uri` are ignored. The
  [trollflow2-footprint](https://github.com/mraspaud/trollflow2-footprint) plugin adds this block
  to the messages.

The server only reads from the collection. For speed, create this index once:

```js
db.products.createIndex({productname: 1, start_time: -1})
```

### Development (PostGIS)

Hot-reloads on source changes; logs requests to the console.

```bash
uv run fastapi dev main.py
```

The server starts at `http://localhost:8000`. Test it:

```
# WMS
http://localhost:8000/30m/?REQUEST=GetCapabilities

# WMTS
http://localhost:8000/30m/wmts/?REQUEST=GetCapabilities
```

### Production

```bash
uv run fastapi run main.py --host 0.0.0.0 --port 8000
```

For multiple workers (recommended behind a reverse proxy):

```bash
uv run uvicorn main:app --host 0.0.0.0 --port 8000 --workers 4
```

## Endpoints

All endpoints share a `{duration}` path prefix (e.g. `30m`, `2h`, `1d`) that sets the time window for data queries.

### WMS

| Request | URL |
|---|---|
| `GetCapabilities` | `GET /{duration}/?REQUEST=GetCapabilities` |
| `GetMap` | `GET /{duration}/?REQUEST=GetMap&...` |
| `GetFeatureInfo` | `GET /{duration}/?REQUEST=GetFeatureInfo&...&I=...&J=...&INFO_FORMAT=...` |

### WMTS

| Request | URL |
|---|---|
| `GetCapabilities` (KVP) | `GET /{duration}/wmts/?REQUEST=GetCapabilities` |
| `GetTile` (KVP) | `GET /{duration}/wmts/?REQUEST=GetTile&LAYER=...&TILEMATRIXSET=...&TILEMATRIX=...&TILEROW=...&TILECOL=...` |
| `GetTile` (REST) | `GET /{duration}/wmts/{layer}/{TileMatrixSet}/{TileMatrix}/{TileRow}/{TileCol}` |
| `GetFeatureInfo` (KVP) | `GET /{duration}/wmts/?REQUEST=GetFeatureInfo&LAYER=...&TILEMATRIXSET=...&TILEMATRIX=...&TILEROW=...&TILECOL=...&I=...&J=...&INFOFORMAT=...` |
| `GetFeatureInfo` (REST) | `GET /{duration}/wmts/{layer}/{TileMatrixSet}/{TileMatrix}/{TileRow}/{TileCol}/{J}/{I}.json` (or `.html`, `.txt`) |

The WMTS capabilities document uses OGC URN CRS identifiers (`urn:ogc:def:crs:EPSG::XXXX`), which OpenLayers resolves correctly via `ol/proj`.

The service title in both WMS and WMTS capabilities includes the duration suffix, e.g. `"Sat-WMS (30m)"`, so clients can distinguish windows.

### GetFeatureInfo: which scene is shown here?

A layer is a mosaic of the scenes of its time window, the newest on top. `GetFeatureInfo` tells which scene is
shown at a pixel of a map (WMS) or of a tile (WMTS), for the same `TIME` as the image:

```json
{"type": "FeatureCollection", "features": [{"type": "Feature",
  "geometry": {"type": "Point", "coordinates": [10500.0, -2179500.0]},
  "properties": {"layer": "sar-ice", "time": "2026-12-09T16:14:17Z",
                 "platform_name": "RS02", "instrument_mode": "ScanSAR Wide"}}]}
```

- The formats are `application/json` (GeoJSON, the default), `text/html` and `text/plain`.
- `time` is the acquisition time of the scene. `platform_name` and `instrument_mode` are told when the catalogue
  has them, which is the case with MongoDB (they are fields of the recorded messages) and not with PostGIS or CSV.
- `credit` is told when a [credit line](#credit-lines) is configured for the platform of the scene.
- Where no scene has data, the collection is empty.
- The answer comes from the footprints in the catalogue, no image is opened. Within a few pixels of the edge of a
  scene, where a footprint can be slightly wider than the data, the map may show the scene underneath instead.

## Configuration

All settings are read at startup, from environment variables with the prefix `SAT_WMS_` or from a
[config file](#using-a-config-file).

| Variable | Default | Description |
|---|---|---|
| `SAT_WMS_DATABASE_URL` | `postgresql://user:pass@localhost/viirs_db` | psycopg connection string, `mongodb://` URL, or path to a `.csv` catalogue |
| `SAT_WMS_MONGODB_COLLECTION` | `products` | Collection holding the product documents when the database URL is a MongoDB one |
| `SAT_WMS_SENSOR` | *(empty)* | MongoDB: serve only the files recorded for this sensor, e.g. `sar` (empty: every sensor) |
| `SAT_WMS_PRODUCTS` | *(empty)* | MongoDB: serve only these product names, comma-separated, e.g. `sar-ice,HH,VV` (empty: all) |
| `SAT_WMS_BASE_URL` | `http://localhost:8000` | Public base URL included in `OnlineResource` |
| `SAT_WMS_WMS_TITLE` | `Sat-WMS` | Base service title in GetCapabilities (duration suffix appended automatically) |
| `SAT_WMS_GRANULE_INTERVAL` | `5m` | Granule repeat cycle (`5m`, `10m`, `15m`, `1h`, …) |
| `SAT_WMS_FORCE_WEBP` | `false` | Serve only WebP tiles (omits PNG from format list) |
| `SAT_WMS_EMPTY_NO_CONTENT` | `false` | Return HTTP 204 instead of a transparent tile when no data is available |
| `SAT_WMS_WMTS_MAX_ZOOM` | `9` | Maximum zoom level advertised and served by WMTS |
| `SAT_WMS_TILE_CACHE_ENTRIES` | `128` | Number of COG tile reads to keep in memory (~1 MB each, so `1024` ≈ 1 GB) |
| `SAT_WMS_LOG_LEVEL` | `info` | Level of the server's own log (see [Request log](#request-log)) |
| `SAT_WMS_TILE_READ_BATCH_SIZE` | `4` | Scenes a WMTS tile reads at a time, newest first; reading stops once the tile has no gaps |
| `SAT_WMS_TILE_CACHE_DIR` | *(disabled)* | Directory for the **disk tile cache** (see [Disk tile cache](#disk-tile-cache)). Leave empty to disable. |
| `SAT_WMS_TILE_CACHE_TTL_DAYS` | `7` | Disk cache TTL in days — tiles older than this are evicted on next access |
| `SAT_WMS_TIMESTEP_MODE` | `interval` | `interval` = fixed-width time buckets (VIIRS-style); `stepped` = discrete "latest + N historical snapshots" (SAR-style) |
| `SAT_WMS_SNAPSHOT_STEP` | `24h` | Step between historical snapshots in `stepped` mode (e.g. `12h`, `24h`, `48h`) |
| `SAT_WMS_SNAPSHOT_COUNT` | `7` | Number of historical snapshots advertised in `stepped` mode |
| `SAT_WMS_LAYER_NAME_PREFIX` | *(empty)* | String prepended to every layer name in GetCapabilities (e.g. `"Sentinel-1 SAR "`). Stripped from inbound layer names on GetMap/GetTile. |
| `SAT_WMS_ALLOWED_DURATIONS` | *(any)* | Comma-separated time windows that may be requested, e.g. `48h,30d`. Other `{duration}` prefixes get a 404. Leave empty to serve any duration. |
| `SAT_WMS_DATA_ROOTS` | *(anywhere)* | Comma-separated directories the catalogued files must lie under, e.g. `/data/imagery`. Entries elsewhere (other paths, links leading out, remote URLs) are skipped and logged. Leave empty to open whatever the catalogue names. |
| `SAT_WMS_MAX_MAP_PIXELS` | `8192` | Largest `WIDTH` or `HEIGHT` accepted by GetMap. The default fits an 8K screen (7680×4320). |
| `SAT_WMS_GETMAP_FROM_TILES` | `false` | Make WMS maps of the tiles of the disk tile cache where they suit, instead of reading the scenes (see [Maps made of tiles](#maps-made-of-tiles)) |
| `SAT_WMS_MAX_WAITING_RENDERS` | `0` *(unbounded)* | How many requests may wait for a render slot (there is one slot per CPU core). Further requests get a 503 with `Retry-After: 1` instead of queueing. |

### Using a config file

Every setting can also be written in a YAML file, under its name without the `SAT_WMS_` prefix and in lower case
(`SAT_WMS_DATABASE_URL` is `database_url`). Lists and mappings are plain YAML there:

```yaml
# /etc/sat_wms/sat_wms.yaml
database_url: mongodb://db.example.com/sat_db
mongodb_collection: files
base_url: https://wms.example.com
wms_title: Ice WMS, SAR
sensor: sar
products: [sar-ice, HH, VV]
supported_crs: [EPSG:3575, EPSG:3857, EPSG:5041, EPSG:4326]
allowed_durations: [6h, 12h, 24h, 48h, 96h]
data_roots: [/data/imagery]
timestep_mode: stepped
snapshot_step: 6h
snapshot_count: 4
force_webp: true
tile_cache_dir: /var/cache/sat_wms
tile_cache_max_size_mb: 20000
max_waiting_renders: 200
credits:
  RS02: "RADARSAT-2 Data and Products © MDA ({year})"
```

- The files are looked for in `/etc/sat_wms/`, in `etc/sat_wms/` of the Python environment and in
  `~/.config/sat_wms/`; every `.yaml` file found there is read. Set `SAT_WMS_CONFIG` to a file or a directory to
  read from another place as well.
- An environment variable wins over the file, so a file can hold the common settings and the environment what
  differs between instances.
- The file is read at startup: restart the server after changing it.
- A password in `database_url` is then in the file: keep it readable by the server's user only, or leave that one
  setting to the environment.

### Credit lines

Data providers often ask for a credit wherever their data is shown. `credits` maps platform names to the text to
show; a name may hold wildcards (`Sentinel-1*`, `*` for every platform, the exact name winning over a pattern),
and `{year}` stands for the year of acquisition:

```yaml
credits:
  RS02: "RADARSAT-2 Data and Products © MacDonald, Dettwiler and Associates Ltd. ({year}) – All Rights Reserved"
  "Sentinel-1*": "Contains modified Copernicus Sentinel data ({year})"
```

- `GetFeatureInfo` tells the credit of the scene under the point, as `credit`. Catalogues that do not record the
  platform (PostGIS, CSV) only get the credit given for `*`.
- The capabilities tell every configured credit with each layer, for the years the layer spans
  (`2025-2026`): as `<Attribution>` in WMS, as `<ows:Abstract>` and in the service's
  `<ows:AccessConstraints>` in WMTS. They list all configured platforms, not only those a layer holds.
- Whether a credit is displayed is up to the client. Nothing is drawn on the images.
- As an environment variable, the mapping is written as JSON: `SAT_WMS_CREDITS='{"RS02": "..."}'`.

### Example production environment

```bash
export SAT_WMS_DATABASE_URL="postgresql://wms:secret@db.example.com/viirs"
export SAT_WMS_BASE_URL="https://wms.example.com"
export SAT_WMS_WMS_TITLE="My Satellite WMS"
export SAT_WMS_GRANULE_INTERVAL="5m"
export SAT_WMS_TILE_CACHE_ENTRIES="512"
```

## Exposing the server

By default the server trusts its clients and its catalogue: any time window can be requested, and any file the
catalogue names is opened. Before making it reachable from outside, set at least these:

```bash
export SAT_WMS_ALLOWED_DURATIONS="48h"            # the windows you actually publish
export SAT_WMS_DATA_ROOTS="/data/imagery"         # where the imagery lives
export SAT_WMS_TILE_CACHE_MAX_SIZE_MB="20000"     # if the disk tile cache is enabled
export SAT_WMS_MAX_WAITING_RENDERS="200"          # shed load instead of queueing without end
```

- **Time windows:** without `SAT_WMS_ALLOWED_DURATIONS` a client can ask for `/100000d/` and make a single request
  span the whole archive.
- **Files:** catalogues are usually filled from messages nobody authenticates. With `SAT_WMS_DATA_ROOTS` set, an
  entry pointing at another file or at a URL is never opened. Give the server's database user read-only access too.
- **Image size:** GetMap memory grows with the image size, not with the number of scenes: an 8192×8192 image needs
  about 1.4 GB while it is rendered, and as many renders run at once as there are CPU cores. Lower
  `SAT_WMS_MAX_MAP_PIXELS` if that is more memory than the machine has; 4096 needs about a third of it.
- **Abandoned requests:** map clients cancel the requests they no longer need when the view moves. A request whose
  client has closed the connection is dropped when its turn to render comes (logged with status 499), and a GetMap in
  progress stops between batches of scenes. The proxy in front must pass the disconnect on (nginx does unless
  `proxy_ignore_client_abort` is on).
- **Overload:** with `SAT_WMS_MAX_WAITING_RENDERS` set, requests beyond that many waiting ones are answered 503 at
  once, so the server stays responsive under a flood. Pick a value well above what one viewer sends in a burst (a
  screenful of tiles is a hundred or more requests); limiting each client is the proxy's job.
- **Front it with a proxy:** bind the server to `127.0.0.1` and let a reverse proxy (e.g. nginx) terminate TLS, limit
  request rates and cache responses by full URL. WMTS tiles are cheap and cacheable; expose only the `/{duration}/wmts`
  paths if outside clients do not need WMS.

Requests with a malformed `TIME` or `BBOX`, an unsupported `CRS` or an oversized image get a 400. A `BBOX` may be as
wide as a client likes: only non-finite values are refused.

## Request log

The server writes one line per request to standard error, with the UTC time, the status, the total time and where
that time went:

```
2026-12-16T10:31:51Z INFO sat_wms.access GET http://host/48h/wmts/sar-ice/NorthPolarLAEAEurope/5/22/16?TIME=... 200 412ms catalogue=4ms wait=0ms read=350ms composite=21ms encode=35ms scenes=9 read_scenes=7 cache=miss
```

| Word | Meaning |
|---|---|
| `catalogue` | Time of the catalogue queries |
| `wait` | Time spent waiting for a free render slot |
| `read` | Time spent reading the scenes (reads served from the in-memory cache are near zero) |
| `composite` | Time spent merging the scenes into one image |
| `encode` | Time spent encoding the image |
| `scenes` | Scenes the catalogue found for the request |
| `read_scenes` | Scenes actually read: reading stops once the image has no gaps left |
| `cache` | `hit` or `miss` of the disk tile cache, when it is enabled |
| `zoom`, `tiles` | For a [map made of tiles](#maps-made-of-tiles): the zoom level of the tiles, and how many |
| `tile_fetch`, `stitch` | For such a map: time to get its tiles (from the cache, or drawn), and to put them together |

A stage the request did not go through is left out, so a tile served from the disk cache has no `read` or `encode`.
The line holds the address of the request and nothing about who made it: no client address, no headers. The
database URL is never logged.

The log is set up only when nothing else has configured logging (for the `sat_wms` loggers or at the root), so
uvicorn's `--log-config` still takes precedence. uvicorn's own access log (`"GET ..." 200 OK`, with the client
address) is separate; turn it off with `--no-access-log` to avoid two lines per request.

## Testing

The test suite uses a CSV-backed stub repository so no database is required. The MongoDB tests need a real server: they start a `mongod` found on the `PATH`, or use the one at `SAT_WMS_TEST_MONGODB_URL`, and are skipped when neither is available. The tests of the PostGIS queries in other projections run against the database at `SAT_WMS_TEST_POSTGIS_URL` (a PostgreSQL database where the PostGIS extension can be created), and are skipped without it.

```bash
# Run all tests
uv run pytest

# Run a single test
uv run pytest tests/test_getmap.py::test_generate_map_returns_png

# With verbose output
uv run pytest -v
```

## Linting

```bash
uv run ruff check src/ tests/ scripts/
```

## Disk tile cache

For long aggregation windows (e.g. 48 h of SAR data, ~250 granules) generating every tile on the fly is expensive even with parallelised COG reads.  The disk tile cache renders each WMTS tile once and stores it to disk; subsequent requests for the same tile are served directly from the file system without touching the database or COGs.

Enable the cache by setting `SAT_WMS_TILE_CACHE_DIR` to a writable directory:

```bash
export SAT_WMS_TILE_CACHE_DIR=/var/cache/sat-wms
export SAT_WMS_TILE_CACHE_TTL_DAYS=7
```

Cache layout: `{cache_dir}/{layer}/{tms_id}/{z}/{y}/{x}_{key}.{ext}`.

The key is a hash of the scenes the tile was drawn from (file name, modification time and size), not of the time or the time window asked for:

- A tile **without gaps** is stored under the scenes that were read to fill it, the newest ones over it. It stays valid while those are the newest scenes over the tile: older scenes hidden under them can leave or enter the time window, and other windows (`12h`, `96h`, ...) and time steps showing the same scenes on top share the tile.
- A tile **with gaps** is stored under all the scenes over it, and is drawn again as soon as that list changes.
- A new scene over a tile, or a scene file that is rewritten, always gives a new key, so a stale tile is never served.

The catalogue is asked for the scenes on every request (a few milliseconds), which is what makes this safe when data arrives late. Tiles not asked for during `tile_cache_ttl_days` days are removed.

### Browser cache

Each tile carries an `ETag` made of the same key. When the `Cache-Control` lifetime of a tile has passed (60 s for the latest time), the browser asks again with `If-None-Match` and gets a `304 Not Modified` without the image if the tile is still the same. Tiles over areas without any scene are answered from a transparent tile that is made once.

Disk usage is roughly `(tiles per session) × (tile size)`.  For SAR at z=5 over a 48 h window, expect ~1–3 MB per tile.

### Maps made of tiles

A WMS map (GetMap) is normally read from the scenes at every request, as its box and size can be anything. With

```bash
export SAT_WMS_GETMAP_FROM_TILES=true
```

a map is instead put together from the tiles of the disk tile cache, whenever it is asked in a projection that has
a tile grid, at a resolution close to one of its zoom levels (within a factor √2, which holds between any two
levels). The tiles it needs that are not in the cache yet are drawn and kept, so maps and WMTS tiles fill the same
cache and both profit: this is what makes animations over WMS, which ask the same box at many times, fast. Each
pixel of the map shows the pixel of the tiles under its centre; a map asked exactly on the grid is the tiles
unchanged.

Maps in other projections, and maps finer than the deepest zoom level (`wmts_max_zoom`), are read from the scenes
as before. Things to know:

- The first map over an area is not faster: its tiles have to be drawn. It needs `tile_cache_dir` to be of use.
- With lossy tiles (WebP) the map is encoded twice, once per tile and once as a whole, and is slightly softer than
  a map read from the scenes.
- A map whose tiles cannot be drawn because the render queue is full (`max_waiting_renders`) gets the same 503.

---

## Stepped timestep mode (SAR / sea-ice charting)

Use `SAT_WMS_TIMESTEP_MODE=stepped` when:

- The data is not time-lapse / animation (no need for fine-grained timestep sliders)
- Clients should be able to view the **latest aggregated image** plus daily/multi-day historical snapshots
- The aggregation window is long (12 h – 48 h) and the data changes slowly

### How it works

In `stepped` mode GetCapabilities advertises a **discrete list of timestamps** in the `<Dimension>` element instead of an `start/end/step` interval:

```xml
<Dimension name="time" units="ISO8601" default="2026-04-21T10:32:00Z">
    2026-04-19T00:00:00Z,2026-04-20T00:00:00Z,2026-04-21T00:00:00Z,2026-04-21T10:32:00Z
</Dimension>
```

- The **last entry**, also the default, is the exact timestamp of the most recent granule in the database.
- Before it come `snapshot_count` steps, `snapshot_step` apart and counted from midnight UTC. The newest
  of them is the last one that is not after the most recent granule: with `snapshot_step: 6h` and a
  granule from 20:18, the steps are 00:00, 06:00, 12:00 and 18:00 of that day.

The client passes one of these times as the `TIME` parameter; the server aggregates `duration` back from that moment (e.g. 48 h).

### Example SAR configuration

```bash
export SAT_WMS_DATABASE_URL=data/sar/sar.csv   # or PostGIS URL
export SAT_WMS_TIMESTEP_MODE=stepped
export SAT_WMS_SNAPSHOT_STEP=24h               # daily historical snapshots
export SAT_WMS_SNAPSHOT_COUNT=7                # 1 week of history
export SAT_WMS_TILE_CACHE_DIR=/var/cache/sat-wms
export SAT_WMS_TILE_CACHE_TTL_DAYS=7

# Start for a 48-hour aggregation window
uv run fastapi run src/sat_wms/app.py  # then request /48h/wmts/...
```

### Tile cache behaviour in stepped mode

When a new SAR granule is ingested the "latest" timestamp shifts.  The next tile request for the new time triggers this logic:

1. The server checks `_latest.txt` for the previous "latest" bucket.
2. For each tile, it queries the DB for granules **added** (newer than the old latest) and **removed** (older than the new window start) that intersect the tile's bounding box.
3. If neither set is non-empty, the old tile file is **hard-linked** to the new bucket key — no re-render, and the previous bucket tile remains accessible (same inode, no disk duplication).
4. If data changed for this tile, the tile is re-rendered from scratch.

For typical SAR orbital tracks covering a fraction of the polar domain, only a small fraction of cached tiles need re-rendering after each new granule.

---

## Preparing SAR COGs for sat-wms

Sentinel-1 IW granules need to be in Cloud-Optimized GeoTIFF format with a properly embedded CRS before sat-wms can serve them.

### GCP-only files (automatic handling)

sat-wms automatically handles COGs that carry **GCPs in EPSG:4326** and no affine transform (the native output of many SAR processors).

The tile or the map is warped straight from the file, with a thin plate spline through the GCPs, from the overview whose pixels fit those asked for (the coarsest one that is at most 10 % coarser).

No configuration is needed.  Files with a conventional affine CRS are passed through unchanged.

### Requirements

| Parameter | Required value | Notes |
|---|---|---|
| CRS | EPSG:3575 (Arctic LAEA) or matching PostGIS SRID | **Must be embedded** — files without a CRS are invisible to rio-tiler |
| Affine transform | Derived from the granule's georeferenced bounding box | |
| Internal tile size | 512 × 512 px | Already set in current granules ✓ |
| Overview levels | 2 / 4 / 8 / 16 / 32 / 64 / **128** | Level 128 covers ~5 km/px; current granules stop at 64 |
| Overview resampling | `AVERAGE` | Preserves radiometry better than `NEAREST` |
| Compression | JPEG + `PHOTOMETRIC=YCBCR` | Baseline; reduces chromatic noise; valid in COGs via GDAL |

### Georeferencing and overview creation

Use `scripts/georeference_sar.py` (see script header for full instructions):

```bash
# 1. Export bbox from PostGIS
psql "$DATABASE_URL" -c \
  "COPY (
     SELECT filename,
            ST_SRID(geom)          AS epsg,
            ST_XMin(geom::box2d)   AS minx,
            ST_YMin(geom::box2d)   AS miny,
            ST_XMax(geom::box2d)   AS maxx,
            ST_YMax(geom::box2d)   AS maxy
     FROM   public.products_sat
     WHERE  product_name = 'sar-ice-log-v'
   ) TO '/tmp/sar_bbox.csv' CSV HEADER"

# 2. Georeference and extend overviews
uv run --group scripts python scripts/georeference_sar.py /tmp/sar_bbox.csv

# 3. Build the CSV catalogue
uv run --group scripts python scripts/make_csv.py \
    --pattern '{start_time:%Y%m%d_%H%M%S}_Sentinel-1{_sensor}_iw_{product_name}_40m.tiff' \
    --srid 3575 \
    data/sar/cog/*.tiff > data/sar/sar.csv

# 4. Start sat-wms in CSV mode
SAT_WMS_DATABASE_URL=data/sar/sar.csv uv run fastapi dev src/sat_wms/app.py
```

### Compression trade-offs

| Compression | Size vs JPEG+YCBCR | Decode speed | Notes |
|---|---|---|---|
| **JPEG + YCBCR** | 1× (baseline) | fast | Current approach; reduces chromatic noise |
| JPEG + RGB | ~+10–20% | fast | More compatible; safe fallback |
| ZSTD + `PREDICTOR=2` | ~5–8× larger | very fast | Lossless; good if storage is not a constraint |
| LZW | ~10× larger | moderate | **Avoid** — confirmed unacceptable for this use case |

For read-speed benchmarking use `scripts/bench_sar.py` (see its header for setup instructions).

---



Apache License 2.0 — see [LICENSE](LICENSE).
