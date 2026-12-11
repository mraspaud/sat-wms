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

The footprint is expected to be precomputed in the working projection of the server
(``footprint_crs``), documents with a footprint in another projection are ignored.
"""

DEFAULT_FOOTPRINT_CRS = "EPSG:3575"


class MongoMetadataRepository:
    """Repository reading product metadata from a MongoDB collection."""

    def __init__(self, collection, footprint_crs=DEFAULT_FOOTPRINT_CRS):
        """Initialise with a pymongo AsyncCollection and the CRS the footprints are stored in."""
        self._collection = collection
        self._footprint_crs = footprint_crs

    async def get_layers(self):
        """Return layer summaries: name, time extent, spatial extent."""
        pipeline = [
            {"$match": {"footprint.crs": self._footprint_crs}},
            {"$group": {
                "_id": "$productname",
                "start_time": {"$min": "$start_time"},
                "end_time": {"$max": "$start_time"},
                "minx": {"$min": "$footprint.minx"},
                "miny": {"$min": "$footprint.miny"},
                "maxx": {"$max": "$footprint.maxx"},
                "maxy": {"$max": "$footprint.maxy"},
            }},
        ]
        cursor = await self._collection.aggregate(pipeline)
        return [
            {
                "layer_name": group["_id"],
                "start_time": group["start_time"],
                "end_time": group["end_time"],
                "bbox": "BOX({} {}, {} {})".format(*(float(group[key]) for key in ("minx", "miny", "maxx", "maxy"))),
            }
            async for group in cursor
        ]

    async def get_latest_time(self, layer_name):
        """Return the timestamp of the most recent granule for a layer, or None."""
        newest = await self._collection.find_one(
            {"productname": layer_name, "footprint.crs": self._footprint_crs},
            sort=[("start_time", -1)],
            projection={"start_time": True},
        )
        return newest["start_time"] if newest else None
