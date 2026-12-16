"""PostGIS-backed metadata repository."""
import logging
import math

import psycopg
import shapely
from psycopg.rows import dict_row

from sat_wms.catalogue import LayerProjections
from sat_wms.config import config
from sat_wms.projections import bounds_in, segment_length

logger = logging.getLogger(__name__)


class PooledMetadataRepository:
    """PostGIS-backed repository that borrows connections from a shared pool."""

    def __init__(self, pool):
        """Initialise with an AsyncConnectionPool."""
        self._pool = pool
        self._layer_projections = LayerProjections()

    @staticmethod
    def _layer_srid_sql():
        """SQL naming ``layer.srid``: the projection of the newest scene of the layer `layer_name`.

        The footprints of a layer are compared in the projection they are stored in. Should the
        layer have them in several, those in the projection of its newest scene are used.
        """
        return f"""
            WITH layer AS MATERIALIZED (
                SELECT ST_SRID(geom) AS srid
                FROM {config["products_table_name"]}
                WHERE product_name = %(layer_name)s
                ORDER BY time DESC
                LIMIT 1
            )"""

    async def get_layers(self):
        """Return layer summaries: name, time extent, spatial extent and the projection that extent is in."""
        async with self._pool.connection() as conn:
            conn.row_factory = dict_row
            async with conn.cursor() as cur:
                await cur.execute(f"""
                    SELECT
                        product_name AS layer_name,
                        MIN(time) AS start_time,
                        MAX(time) AS end_time,
                        ST_Extent(geom)::text AS bbox,
                        'EPSG:' || ST_SRID(geom) AS bbox_crs
                    FROM {config["products_table_name"]}
                    GROUP BY product_name, ST_SRID(geom);
                """)
                return self._layer_projections.summarise(await cur.fetchall())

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
        # The box is densified before it is put in the projection of the layer, to follow its curved edges.
        intersecting = """
              AND ST_Intersects(geom, ST_Transform(
                  ST_Segmentize(ST_MakeEnvelope(%(minx)s, %(miny)s, %(maxx)s, %(maxy)s, %(srid)s), %(segment_length)s),
                  layer.srid))"""
        sql = f"""
            {self._layer_srid_sql()}
            SELECT filename, ST_AsBinary(ST_Collect(geom)) AS footprint, layer.srid AS srid
            FROM {config["products_table_name"]}, layer
            WHERE product_name = %(layer_name)s
              AND time >= %(start_dt)s
              AND time <= %(end_dt)s
              AND ST_SRID(geom) = layer.srid{{intersecting}}
            GROUP BY filename, time, layer.srid
            ORDER BY time DESC;
        """
        params = {
            "layer_name": layer_name,
            "start_dt": start_dt,
            "end_dt": end_dt,
            "minx": minx, "miny": miny, "maxx": maxx, "maxy": maxy,
            "srid": src_srid, "segment_length": segment_length(bbox_list, f"EPSG:{src_srid}"),
        }
        try:
            rows = await self._rows(sql.format(intersecting=intersecting), params)
        except psycopg.errors.InternalError_ as error:
            # PostGIS cannot put the box in the projection of the layer (it reaches beyond where that
            # projection ends): as in the other backends, it is then taken to cover the whole layer.
            logger.warning("Box of the request not placed in the projection of layer %s, all its scenes "
                           "of the time window are listed: %s", layer_name, str(error).splitlines()[0])
            time_only = {key: params[key] for key in ("layer_name", "start_dt", "end_dt")}
            rows = await self._rows(sql.format(intersecting=""), time_only)
        assets = []
        for row in rows:
            # In Python, where a vertex that has no place in the projection of the request is passed over.
            bbox = bounds_in(shapely.from_wkb(bytes(row["footprint"])), f"EPSG:{row['srid']}", f"EPSG:{src_srid}")
            if bbox is not None:
                assets.append({"filename": row["filename"], "bbox": bbox, "bbox_srid": src_srid})
        return assets

    async def get_scene_at(self, layer_name, x, y, start_dt, end_dt, src_srid=3575):
        """Describe the newest scene of the time window whose footprint covers the point, or None."""
        if not (math.isfinite(x) and math.isfinite(y)):
            return None
        sql = f"""
            {self._layer_srid_sql()}
            SELECT time
            FROM {config["products_table_name"]}, layer
            WHERE product_name = %(layer_name)s
              AND time >= %(start_dt)s
              AND time <= %(end_dt)s
              AND ST_SRID(geom) = layer.srid
              AND ST_Intersects(geom, ST_Transform(ST_SetSRID(ST_MakePoint(%(x)s, %(y)s), %(srid)s), layer.srid))
            ORDER BY time DESC
            LIMIT 1;
        """
        params = {"layer_name": layer_name, "start_dt": start_dt, "end_dt": end_dt, "x": x, "y": y, "srid": src_srid}
        try:
            rows = await self._rows(sql, params)
        except psycopg.errors.InternalError_:
            # PostGIS cannot put the point in the projection of the layer: no scene of the layer is there.
            return None
        return {"time": rows[0]["time"]} if rows else None

    async def _rows(self, sql, params):
        """Run a query and return its rows."""
        async with self._pool.connection() as conn:
            conn.row_factory = dict_row
            async with conn.cursor() as cur:
                await cur.execute(sql, params)
                return await cur.fetchall()
