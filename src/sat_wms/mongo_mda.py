"""MongoDB-backed metadata repository.

The collection holds one document per product file, as recorded from the posttroll
messages published by trollflow2 (for example by pytroll-db). The fields used are::

    {
        "uri": "/data/20261209_161417-RS02-sar-ice-log.tiff",
        "productname": "sar-ice-log",
        "start_time": datetime(2026, 12, 9, 16, 14, 17),
        "footprint": {
            "crs": "EPSG:3575",
            "minx": ..., "miny": ..., "maxx": ..., "maxy": ...,
            "geometry": "POLYGON((...))",
        },
    }

The footprints of a layer are expected to be precomputed in one projection, named by their
``crs``: the server takes it from the documents. Should a layer have footprints in several
projections, that of its newest scene is used, the others are left out, and a warning says so.
Documents without ``uri`` or footprint are ignored.
"""
import math
import time
from urllib.parse import urlparse

import shapely
from shapely.geometry import box

from sat_wms import projections
from sat_wms.catalogue import LayerProjections

# How long, in seconds, the projection found for a layer is relied on before it is looked up again.
_PROJECTION_KEPT_FOR = 300.0


class MongoMetadataRepository:
    """Repository reading product metadata from a MongoDB collection."""

    def __init__(self, collection, sensor=None, products=None):
        """Initialise with a pymongo AsyncCollection.

        With a `sensor`, only the files recorded for that sensor are seen; with `products`, only
        the files of those product names. Without them, every file with a footprint is.
        """
        self._collection = collection
        self._sensor = sensor or None
        self._products = list(products) if products else None
        self._projections = {}
        self._layer_projections = LayerProjections()

    async def _projection_of(self, layer_name):
        """Return the projection the footprints of a layer are in, None for a layer without footprints.

        It is looked up in the collection now and then, not for every request.
        """
        if self._products is not None and layer_name not in self._products:
            return None
        known = self._projections.get(layer_name)
        if known is not None and known[0] > time.monotonic():
            return known[1]
        # Both steps are answered from the index on (footprint.crs, productname, start_time).
        newest_in = {}
        for crs in await self._collection.distinct("footprint.crs"):
            if not isinstance(crs, str):
                continue
            newest = await self._collection.find_one(self._files(crs, layer_name), sort=[("start_time", -1)],
                                                     projection={"start_time": True})
            if newest is not None:
                newest_in[crs] = newest["start_time"]
        found = sorted(newest_in)
        projection = max(found, key=newest_in.get) if found else None
        self._projections[layer_name] = (time.monotonic() + _PROJECTION_KEPT_FOR, projection)
        self._layer_projections.report(layer_name, found, projection)
        return projection

    def _files(self, projection=None, layer_name=None, start_dt=None, end_dt=None):
        """Query for the documents of the catalogue: those that name a file and have a footprint.

        Narrowed to the footprints in a projection, to a layer, and to a time window, when these are given.
        """
        # That the uri is a string, and the sensor the one of the catalogue, is asked in a way no index
        # answers: the database would otherwise weigh an index on the uri or on the sensor, which
        # every document is in, against the one on the footprints.
        asked_of_each = [{"$eq": [{"$type": "$uri"}, "string"]}]
        if self._sensor is not None:
            # A file is recorded with one sensor or with a list of them.
            sensors = {"$cond": [{"$isArray": "$sensor"}, "$sensor", ["$sensor"]]}
            asked_of_each.append({"$in": [self._sensor, sensors]})
        query = {"footprint.crs": projection if projection is not None else {"$type": "string"},
                 "$expr": {"$and": asked_of_each}}
        if layer_name is not None:
            query["productname"] = layer_name
        elif self._products is not None:
            query["productname"] = {"$in": self._products}
        if start_dt is not None:
            query["start_time"] = {"$gte": start_dt, "$lte": end_dt}
        return query

    async def get_layers(self):
        """Return layer summaries: name, time extent, spatial extent and the projection that extent is in."""
        pipeline = [
            {"$match": self._files()},
            {"$group": {
                "_id": {"name": "$productname", "crs": "$footprint.crs"},
                "start_time": {"$min": "$start_time"},
                "end_time": {"$max": "$start_time"},
                "minx": {"$min": "$footprint.minx"},
                "miny": {"$min": "$footprint.miny"},
                "maxx": {"$max": "$footprint.maxx"},
                "maxy": {"$max": "$footprint.maxy"},
            }},
        ]
        return self._layer_projections.summarise([
            {
                "layer_name": group["_id"]["name"],
                "start_time": group["start_time"],
                "end_time": group["end_time"],
                "bbox": "BOX({} {}, {} {})".format(*(float(group[key]) for key in ("minx", "miny", "maxx", "maxy"))),
                "bbox_crs": group["_id"]["crs"],
            }
            async for group in await self._collection.aggregate(pipeline)
        ])

    async def get_latest_time(self, layer_name):
        """Return the timestamp of the most recent granule for a layer, or None."""
        projection = await self._projection_of(layer_name)
        if projection is None:
            return None
        newest = await self._collection.find_one(
            self._files(projection, layer_name),
            sort=[("start_time", -1)],
            projection={"start_time": True},
        )
        return newest["start_time"] if newest else None

    async def get_map_assets(self, layer_name, bbox_list, start_dt, end_dt, src_srid=3575):
        """Return assets (filename + bbox) of granules intersecting the bbox within the time window."""
        projection = await self._projection_of(layer_name)
        if projection is None or not all(map(math.isfinite, bbox_list)):
            return []
        request_crs = f"EPSG:{src_srid}"
        query = self._files(projection, layer_name, start_dt, end_dt)
        requested = _reproject_box(bbox_list, request_crs, projection)
        if requested is not None:
            minx, miny, maxx, maxy = requested.bounds
            query.update({
                "footprint.minx": {"$lte": maxx}, "footprint.maxx": {"$gte": minx},
                "footprint.miny": {"$lte": maxy}, "footprint.maxy": {"$gte": miny},
            })
            shapely.prepare(requested)
        cursor = self._collection.find(query, projection={"uri": True, "footprint.geometry": True},
                                       sort=[("start_time", -1)])
        assets = []
        async for document in cursor:
            footprint = shapely.from_wkt(document["footprint"]["geometry"])
            if requested is not None and not requested.intersects(footprint):
                continue
            bbox = projections.bounds_in(footprint, projection, request_crs)
            if bbox is None:
                continue
            assets.append({"filename": uri_to_filename(document["uri"]), "bbox": bbox, "bbox_srid": src_srid})
        return assets

    async def get_scene_at(self, layer_name, x, y, start_dt, end_dt, src_srid=3575):
        """Describe the newest scene of the time window whose footprint covers the point, or None.

        This is the scene a map of that window shows at the point, as far as the footprints tell.
        """
        projection = await self._projection_of(layer_name)
        if projection is None:
            return None
        request_crs = f"EPSG:{src_srid}"
        if request_crs != projection:
            x, y = projections.transformer(request_crs, projection).transform(x, y)
        if not (math.isfinite(x) and math.isfinite(y)):
            return None
        query = self._files(projection, layer_name, start_dt, end_dt) | {
            "footprint.minx": {"$lte": x}, "footprint.maxx": {"$gte": x},
            "footprint.miny": {"$lte": y}, "footprint.maxy": {"$gte": y},
        }
        fields = {"start_time": True, "footprint.geometry": True, **dict.fromkeys(_SCENE_FIELDS, True)}
        point = shapely.Point(x, y)
        async for document in self._collection.find(query, projection=fields, sort=[("start_time", -1)]):
            if shapely.from_wkt(document["footprint"]["geometry"]).intersects(point):
                scene = {"time": document["start_time"]}
                scene.update({field: document[field] for field in _SCENE_FIELDS if document.get(field) is not None})
                return scene
        return None


# What is told about a scene, besides its time, when the recorded message has it.
_SCENE_FIELDS = ("platform_name", "instrument_mode")


def uri_to_filename(uri):
    """Turn a recorded URI into something the server can open.

    Local files are recorded either as plain paths or, by pytroll-db, as ``ssh://host/path``:
    those are read from the path. Remote URIs (s3, https...) are kept as they are.
    """
    parsed = urlparse(uri)
    if parsed.scheme in ("", "file", "ssh"):
        return parsed.path
    return uri


def _reproject_box(bbox, src_crs, dst_crs):
    """Reproject a bounding box to a polygon in another CRS, or None if it has no sensible outline there.

    The edges are densified first, so that edges that get curved by the reprojection
    (e.g. parallels in a polar projection) are followed faithfully. The densification gets
    coarser for very large boxes, so that the cost stays bounded whatever a client asks for.
    """
    outline = box(*bbox)
    if src_crs == dst_crs:
        return outline
    outline = shapely.segmentize(outline, projections.segment_length(bbox, src_crs))
    transformer = projections.transformer(src_crs, dst_crs)
    coords = shapely.get_coordinates(outline)
    xs, ys = transformer.transform(coords[:, 0], coords[:, 1])
    if not (all(map(math.isfinite, xs)) and all(map(math.isfinite, ys))):
        return None
    reprojected = shapely.make_valid(shapely.Polygon(list(zip(xs, ys, strict=True))))
    return None if reprojected.is_empty else reprojected
