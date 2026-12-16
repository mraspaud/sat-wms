"""PostGIS-backed metadata repository."""
import math

from psycopg.rows import dict_row

from sat_wms.config import config
from sat_wms.postgis_utils import parse_postgis_box

# Upper bound on how finely the edges of a requested box are densified before reprojection.
_MAX_SEGMENTS_PER_EDGE = 256


class PooledMetadataRepository:
    """PostGIS-backed repository that borrows connections from a shared pool."""

    def __init__(self, pool):
        """Initialise with an AsyncConnectionPool."""
        self._pool = pool

    async def get_layers(self):
        """Return layer summaries: name, time extent, spatial extent."""
        async with self._pool.connection() as conn:
            conn.row_factory = dict_row
            async with conn.cursor() as cur:
                await cur.execute(f"""
                    SELECT
                        product_name AS layer_name,
                        MIN(time) AS start_time,
                        MAX(time) AS end_time,
                        ST_Extent(geom)::text AS bbox
                    FROM {config["products_table_name"]}
                    GROUP BY product_name;
                """)
                return await cur.fetchall()

    async def get_latest_time(self, layer_name):
        """Return the timestamp of the most recent granule for a layer, or None."""
        async with self._pool.connection() as conn:
            conn.row_factory = dict_row
            async with conn.cursor() as cur:
                await cur.execute(
                    f"SELECT MAX(time) AS t FROM {config['products_table_name']} WHERE product_name = %s",
                    (layer_name,),
                )
                row = await cur.fetchone()
                return row["t"] if row else None

    async def get_map_assets(self, layer_name, bbox_list, start_dt, end_dt, src_srid=3575):
        """Return assets (filename + bbox) of granules intersecting the bbox within the time window."""
        minx, miny, maxx, maxy = bbox_list
        # Segmentize the bbox before reprojecting to EPSG:3575 so that curved edges
        # (e.g. latitude lines in polar projections) are faithfully represented.
        # Units match the source CRS: degrees for geographic (4326), metres for projected.
        # The step grows with the box, so that the database's work stays bounded however wide the view is.
        finest = 1.0 if src_srid == 4326 else 1e5
        segment_length = max(finest, max(maxx - minx, maxy - miny) / _MAX_SEGMENTS_PER_EDGE)
        envelope_sql = (
            "ST_Segmentize(ST_MakeEnvelope(%(minx)s, %(miny)s, %(maxx)s, %(maxy)s, %(srid)s), %(segment_length)s)"
        )
        async with self._pool.connection() as conn:
            conn.row_factory = dict_row
            async with conn.cursor() as cur:
                await cur.execute(f"""
                    SELECT filename,
                           ST_Extent(ST_Transform(geom, %(src_srid)s))::text AS granule_bbox,
                           %(src_srid)s AS bbox_srid
                    FROM {config["products_table_name"]}
                    WHERE product_name = %(layer_name)s
                      AND time >= %(start_dt)s
                      AND time <= %(end_dt)s
                      AND ST_Intersects(
                            geom,
                            ST_Transform({envelope_sql}, 3575)
                          )
                    GROUP BY filename, time
                    ORDER BY time DESC;
                """, {
                    "layer_name": layer_name,
                    "start_dt": start_dt,
                    "end_dt": end_dt,
                    "minx": minx, "miny": miny, "maxx": maxx, "maxy": maxy,
                    "srid": src_srid, "src_srid": src_srid, "segment_length": segment_length,
                })
                rows = await cur.fetchall()
                return [
                    {"filename": row["filename"], "bbox": parse_postgis_box(row["granule_bbox"]),
                     "bbox_srid": row["bbox_srid"]}
                    for row in rows
                ]

    async def get_scene_at(self, layer_name, x, y, start_dt, end_dt, src_srid=3575):
        """Describe the newest scene of the time window whose footprint covers the point, or None."""
        if not (math.isfinite(x) and math.isfinite(y)):
            return None
        async with self._pool.connection() as conn:
            conn.row_factory = dict_row
            async with conn.cursor() as cur:
                await cur.execute(f"""
                    SELECT time
                    FROM {config["products_table_name"]}
                    WHERE product_name = %(layer_name)s
                      AND time >= %(start_dt)s
                      AND time <= %(end_dt)s
                      AND ST_Intersects(geom, ST_Transform(ST_SetSRID(ST_MakePoint(%(x)s, %(y)s), %(srid)s), 3575))
                    ORDER BY time DESC
                    LIMIT 1;
                """, {"layer_name": layer_name, "start_dt": start_dt, "end_dt": end_dt, "x": x, "y": y,
                      "srid": src_srid})
                row = await cur.fetchone()
                return {"time": row["time"]} if row else None
