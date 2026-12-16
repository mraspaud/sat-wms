"""CSV-backed metadata repository and MDA factory."""
import csv
import math
from datetime import datetime, timezone
from functools import lru_cache

from pyproj import Transformer
from shapely import wkt
from shapely.geometry import Point, box


class LocalMetadataRepository:
    """CSV-backed stub that simulates PostGIS queries using Shapely."""

    def __init__(self, csv_path=None):
        """Initialise, optionally loading granules from a CSV file."""
        self.granules = []
        if csv_path:
            self._load(csv_path)

    def _load(self, csv_path):
        with open(csv_path) as f:
            for row in csv.DictReader(f):
                self.granules.append({
                    "product_name": row["product_name"],
                    "time": datetime.fromisoformat(row["time"]).replace(tzinfo=timezone.utc),
                    "srid": int(row["srid"]),
                    "geom": wkt.loads(row["geom_wkt"]),
                    "filename": row["filename"],
                })

    async def get_layers(self):
        """Simulate: SELECT product_name, MIN(time), MAX(time), ST_Extent(geom)..."""
        products = {}
        for g in self.granules:
            name = g["product_name"]
            if name not in products:
                products[name] = {"start": g["time"], "end": g["time"], "geoms": []}
            products[name]["start"] = min(products[name]["start"], g["time"])
            products[name]["end"] = max(products[name]["end"], g["time"])
            products[name]["geoms"].append(g["geom"])

        results = []
        for name, data in products.items():
            total = box(*data["geoms"][0].bounds)
            for geo in data["geoms"]:
                total = total.union(geo)
            minx, miny, maxx, maxy = total.bounds
            results.append({
                "layer_name": name,
                "start_time": data["start"],
                "end_time": data["end"],
                "bbox": f"BOX({minx} {miny}, {maxx} {maxy})",
            })
        return results

    async def get_latest_time(self, layer_name):
        """Return the timestamp of the most recent granule for a layer, or None."""
        times = [g["time"] for g in self.granules if g["product_name"] == layer_name]
        return max(times) if times else None

    async def get_map_assets(self, layer_name, bbox_list, start_dt, end_dt, src_srid=3575):
        """Simulate ST_Intersects + time filter. src_srid is ignored (geometries share the same CRS)."""
        query_box = box(*bbox_list)
        matches = [
            g for g in self.granules
            if g["product_name"] == layer_name
            and start_dt <= g["time"] <= end_dt
            and g["geom"].intersects(query_box)
        ]
        matches.sort(key=lambda g: g["time"], reverse=True)
        return [
            {"filename": g["filename"], "bbox": tuple(float(v) for v in g["geom"].bounds), "bbox_srid": g["srid"]}
            for g in matches
        ]

    async def get_scene_at(self, layer_name, x, y, start_dt, end_dt, src_srid=3575):
        """Describe the newest scene of the time window whose footprint covers the point, or None."""
        newest = None
        for g in self.granules:
            if g["product_name"] != layer_name or not start_dt <= g["time"] <= end_dt:
                continue
            if newest is not None and g["time"] <= newest["time"]:
                continue
            if g["geom"].intersects(_point_in(x, y, src_srid, g["srid"])):
                newest = g
        return {"time": newest["time"]} if newest else None


def _point_in(x, y, src_srid, dst_srid):
    """The point as a geometry in the CRS of a granule (an empty one if it cannot be projected there)."""
    if src_srid != dst_srid:
        x, y = _transformer(src_srid, dst_srid).transform(x, y)
    return Point(x, y) if math.isfinite(x) and math.isfinite(y) else Point()


@lru_cache(maxsize=16)
def _transformer(src_srid, dst_srid):
    return Transformer.from_crs(f"EPSG:{src_srid}", f"EPSG:{dst_srid}", always_xy=True)


def make_mda(conn_str: str) -> "LocalMetadataRepository":
    """Return a LocalMetadataRepository loaded from a CSV file."""
    return LocalMetadataRepository(conn_str)
