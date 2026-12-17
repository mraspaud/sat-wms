"""Application configuration."""
from donfig import Config

config = Config("sat_wms", defaults=[{
    "database_url": "postgresql://user:pass@localhost/viirs_db",
    "base_url": "http://localhost:8000",
    "wms_title": "Sat-WMS",
    "log_level": "info",
    "supported_crs": ["EPSG:3575", "EPSG:3857", "EPSG:5041", "EPSG:4326"],
    "granule_interval": "5m",
    "force_webp": False,
    "empty_no_content": False,
    "wmts_max_zoom": 9,
    # Number of (filepath, bbox, crs, width, height) combinations to keep in the
    # in-process tile read cache. Each entry holds a NumPy masked array; at
    # 512×512 RGBA that's roughly 1 MB per entry, so 1024 ≈ 1 GB.
    "tile_cache_entries": 128,
    # Scenes a WMTS tile reads at a time, newest first, before checking whether it is filled.
    # Small values skip the older scenes of tiles the newest ones cover; large values read
    # everything at once.
    "tile_read_batch_size": 4,
    "products_table_name": "public.products_sat",
    # MongoDB catalogue (database_url starting with mongodb://): the collection holding the
    # recorded product messages.
    "mongodb_collection": "products",
    # What a MongoDB catalogue serves of a collection shared with other data: the files recorded
    # for this sensor (e.g. "sar"), and those of these product names (e.g. ["sar-ice", "HH"]).
    # Empty: every sensor, every product.
    "sensor": "",
    "products": [],
    # Disk tile cache: set tile_cache_dir to a writable path to enable.
    "tile_cache_dir": "",
    "tile_cache_ttl_days": 7,
    "tile_cache_max_size_mb": 0,
    "timestep_mode": "interval",
    "snapshot_step": "24h",
    "snapshot_count": 7,
    "layer_name_prefix": "",
    "max_map_pixels": 8192,
    # Make maps (WMS GetMap) of the tiles of the tile service where they suit, instead of reading
    # the scenes: maps and tiles then share the tile cache. Needs tile_cache_dir to be of use.
    "getmap_from_tiles": False,
    # Time windows (the duration prefix of the URLs) that may be requested, e.g. ["48h", "30d"].
    # Empty: any duration is served, and clients decide how much of the archive a request spans.
    "allowed_durations": [],
    # Directories the catalogue entries must lie under to be opened, e.g. ["/data/imagery"].
    # Empty: whatever the catalogue names is opened, remote URLs included.
    "data_roots": [],
    # How many requests may wait for a render slot (there are as many slots as CPU cores). Further
    # requests get a 503 with Retry-After instead of joining the queue. 0: the queue is unbounded.
    "max_waiting_renders": 0,
    "cors_allow_origins": ["*"],
    # Credit lines the data providers ask for, by platform name (wildcards allowed, "*" for all),
    # e.g. {"RS02": "RADARSAT-2 Data and Products © MDA ({year})"}; {year} is the year of
    # acquisition. Shown with feature info and with the layers in the capabilities.
    "credits": {},
}])

_DEFAULT_CRS = ["EPSG:3575", "EPSG:3857", "EPSG:5041", "EPSG:4326"]


def get_supported_crs() -> list[str]:
    """Return the configured CRS list, accepting both YAML lists and comma-separated env-var strings."""
    value = config.get("supported_crs")
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return list(value) if value else _DEFAULT_CRS


def get_allowed_durations() -> list[str]:
    """Return the durations that may be requested (empty: any), accepting lists and comma-separated strings."""
    return _as_list(config.get("allowed_durations"))


def get_data_roots() -> list[str]:
    """Return the directories files may be read from (empty: anywhere), accepting lists and comma-separated strings."""
    return _as_list(config.get("data_roots"))


def get_products() -> list[str]:
    """Return the product names a MongoDB catalogue serves (empty: all), accepting lists and comma-separated strings."""
    return _as_list(config.get("products"))


def _as_list(value) -> list[str]:
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return list(value) if value else []


def get_cors_allow_origins() -> list[str]:
    """Return the configured CORS allow-origins list, normalising string env-vars to a list."""
    value = config.get("cors_allow_origins")
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return list(value) if value else ["*"]
