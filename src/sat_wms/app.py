"""WMS server entry point."""
import contextlib
import logging
import time
from datetime import timedelta

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware

from sat_wms import timings
from sat_wms.capabilities import generate_capabilities
from sat_wms.config import config, get_allowed_durations, get_cors_allow_origins, get_supported_crs
from sat_wms.local_mda import make_mda
from sat_wms.logs import configure_logging
from sat_wms.rendering import RenderOptions, format_from_params
from sat_wms.time_utils import parse_duration
from sat_wms.tms_registry import build_registry
from sat_wms.wmts import TileCoord, generate_tile, generate_wmts_capabilities
from sat_wms.xml_templates import TEMPLATES

logger = logging.getLogger("sat_wms.access")


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialise shared resources (MDA, connection pool) on startup."""
    configure_logging()
    build_registry(get_supported_crs())
    conn_str = config.get("database_url")
    if conn_str.endswith(".csv"):
        app.state.mda = make_mda(conn_str)
        yield
    elif conn_str.startswith(("mongodb://", "mongodb+srv://")):
        from pymongo import AsyncMongoClient  # noqa: PLC0415

        from sat_wms.mongo_mda import MongoMetadataRepository  # noqa: PLC0415
        async with AsyncMongoClient(conn_str) as client:
            collection = client.get_default_database()[config.get("mongodb_collection")]
            app.state.mda = MongoMetadataRepository(collection, footprint_crs=config.get("footprint_crs"))
            yield
    else:
        from psycopg_pool import AsyncConnectionPool  # noqa: PLC0415

        from sat_wms.pg_mda import PooledMetadataRepository  # noqa: PLC0415
        async with AsyncConnectionPool(conn_str, min_size=2, max_size=10) as pool:
            app.state.mda = PooledMetadataRepository(pool)
            yield


# The generated API documentation describes nothing an OGC client needs, so it is not served.
app = FastAPI(title=config.get("wms_title"), lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(CORSMiddleware, allow_origins=get_cors_allow_origins(), allow_methods=["GET"])


class AccessLogMiddleware:
    """Log each request with its status and duration.

    A plain ASGI middleware on purpose: Starlette's ``BaseHTTPMiddleware`` (what
    ``@app.middleware("http")`` builds) hides a closed connection from the handlers, which then
    cannot tell that a client has left and render images nobody waits for.
    """

    def __init__(self, app):
        """Wrap the ASGI application."""
        self.app = app

    async def __call__(self, scope, receive, send):
        """Pass the request on untouched, noting the status of the response."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        t0 = time.perf_counter()
        status = 500
        record = timings.start()

        async def send_and_note_status(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_and_note_status)
        finally:
            ms = (time.perf_counter() - t0) * 1000
            breakdown = record.summary()
            logger.info("%s %s %d %.0fms%s", scope["method"], Request(scope).url, status, ms,
                        f" {breakdown}" if breakdown else "")


app.add_middleware(AccessLogMiddleware)


@app.get("/{duration_str}/wmts/")
@app.get("/{duration_str}/wmts")
async def wmts_endpoint(duration_str: str, request: Request):
    """Dispatch WMTS requests."""
    duration = _duration(duration_str)
    mda = request.app.state.mda
    params = _uppercase_params(request)
    prefix = config.get("layer_name_prefix") or ""
    request_type = params.get("REQUEST", "GetCapabilities").upper()
    if request_type == "GETCAPABILITIES":
        options = RenderOptions.from_config()
        online_resource = f"{config.get('base_url')}/{duration_str}/"
        return await generate_wmts_capabilities(
            mda,
            request=request,
            online_resource=online_resource,
            supported_crs=get_supported_crs(),
            interval_min=options.interval_min,
            force_webp=options.force_webp,
            wmts_max_zoom=options.wmts_max_zoom,
            duration_str=duration_str,
            layer_name_prefix=prefix,
        )

    if request_type == "GETFEATUREINFO":
        tile, layer = _wmts_kvp_tile(params)
        return await _tile_feature_info(mda, layer, prefix, tile, (params.get("I"), params.get("J")), duration,
                                        params, params.get("INFOFORMAT") or params.get("INFO_FORMAT"))

    if request_type and request_type.upper() != "GETTILE":
        raise HTTPException(status_code=400,
                            detail="Only GetTile and GetFeatureInfo are supported at this KVP endpoint.")

    return await _handle_wmts_get_tile(mda, params, prefix, duration, request)


@app.get("/{duration_str}/wmts/{layer}/{tms_id}/{z}/{y}/{x}")
async def wmts_tile_endpoint(
    duration_str: str, layer: str, tms_id: str, z: int, y: int, x: int, request: Request,
):
    """Dispatch WMTS GetTile requests."""
    duration = _duration(duration_str)
    mda = request.app.state.mda
    params = _uppercase_params(request)
    prefix = config.get("layer_name_prefix") or ""
    tile = TileCoord(tms_id, z, y, x)
    return await _dispatch_get_tile(
        mda, _strip_layer_prefix(layer, prefix), tile, params, duration, request,
    )


@app.get("/{duration_str}/wmts/{layer}/{tms_id}/{z}/{y}/{x}/{j}/{i_and_format}")
async def wmts_feature_info_endpoint(  # noqa: PLR0913
    duration_str: str, layer: str, tms_id: str, z: int, y: int, x: int, j: str, i_and_format: str, request: Request,
):
    """Dispatch WMTS GetFeatureInfo requests: row J and column I of a pixel of the tile, then the format."""
    from sat_wms.featureinfo import INFO_EXTENSIONS  # noqa: PLC0415
    duration = _duration(duration_str)
    i, _, extension = i_and_format.rpartition(".")
    if extension not in INFO_EXTENSIONS:
        raise HTTPException(status_code=400, detail=f"The address must end in one of {', '.join(INFO_EXTENSIONS)}.")
    prefix = config.get("layer_name_prefix") or ""
    return await _tile_feature_info(request.app.state.mda, layer, prefix, TileCoord(tms_id, z, y, x), (i, j),
                                    duration, _uppercase_params(request), INFO_EXTENSIONS[extension])


@app.get("/{duration_str}/")
@app.get("/{duration_str}")
async def wms_endpoint(duration_str: str, request: Request):
    """Dispatch WMS requests."""
    duration = _duration(duration_str)
    params = _uppercase_params(request)

    version = params.get("VERSION")
    if version and version != "1.3.0":
        return _wms_exception(f"VERSION {version!r} is not supported; only 1.3.0 is implemented.")

    mda = request.app.state.mda
    options = RenderOptions.from_config()
    online_resource = f"{config.get('base_url')}/{duration_str}/"
    prefix = config.get("layer_name_prefix") or ""

    match (params.get("REQUEST") or "").upper():
        case "GETCAPABILITIES":
            return await generate_capabilities(
                mda,
                request=request,
                online_resource=online_resource,
                supported_crs=get_supported_crs(),
                interval_min=options.interval_min,
                force_webp=options.force_webp,
                duration_str=duration_str,
                layer_name_prefix=prefix,
            )
        case "GETMAP":
            from pyproj.exceptions import CRSError  # noqa: PLC0415

            from sat_wms.getmap import WmsRequestError, generate_map  # noqa: PLC0415
            if "LAYERS" in params and prefix:
                params = dict(params)
                params["LAYERS"] = _strip_layer_prefix(params["LAYERS"], prefix)
            try:
                return await generate_map(mda, params, duration,
                                          options=options,
                                          range_header=request.headers.get("range"),
                                          client_gone=request.is_disconnected)
            except CRSError as exc:
                return _wms_exception(str(exc), code="InvalidCRS")
            except WmsRequestError as exc:
                return _wms_exception(str(exc), code=exc.code)
            except Exception:
                logger.exception("GetMap failed")
                return _wms_exception("An internal server error occurred.")
        case "GETFEATUREINFO":
            return await _handle_wms_feature_info(mda, params, prefix, duration)
        case _:
            return Response("Unknown REQUEST type", status_code=400)


async def _handle_wms_feature_info(mda, params: dict, prefix: str, duration: timedelta) -> Response:
    """Answer a WMS GetFeatureInfo request, or explain what is wrong with it."""
    from pyproj.exceptions import CRSError  # noqa: PLC0415

    from sat_wms.featureinfo import generate_feature_info  # noqa: PLC0415
    from sat_wms.getmap import WmsRequestError  # noqa: PLC0415
    asked_layer = params.get("QUERY_LAYERS") or params.get("LAYERS")
    params = {key: _strip_layer_prefix(value, prefix) if key in ("LAYERS", "QUERY_LAYERS") else value
              for key, value in params.items()}
    try:
        return await generate_feature_info(mda, params, duration, layer_title=asked_layer)
    except CRSError as exc:
        return _wms_exception(str(exc), code="InvalidCRS")
    except WmsRequestError as exc:
        return _wms_exception(str(exc), code=exc.code)
    except Exception:
        logger.exception("GetFeatureInfo failed")
        return _wms_exception("An internal server error occurred.")


def _wmts_kvp_tile(params: dict) -> tuple[TileCoord, str]:
    """The tile and the layer (as the client names it) of a WMTS KVP request."""
    layer = params.get("LAYER") or ""
    tms_id = params.get("TILEMATRIXSET")
    z_str = params.get("TILEMATRIX")
    y_str = params.get("TILEROW")
    x_str = params.get("TILECOL")
    if not layer or None in (tms_id, z_str, y_str, x_str):
        raise HTTPException(status_code=400, detail="Missing required WMTS KVP parameters.")
    try:
        return TileCoord(tms_id, int(z_str), int(y_str), int(x_str)), layer
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="TILEMATRIX, TILEROW, TILECOL must be integers.") from exc


async def _tile_feature_info(mda, layer: str, prefix: str, tile: TileCoord, pixel: tuple, duration: timedelta,
                             params: dict, info_format: str | None) -> Response:
    """Answer a WMTS GetFeatureInfo request for the (I, J) `pixel` of `tile`."""
    from sat_wms.featureinfo import generate_tile_feature_info  # noqa: PLC0415
    if None in pixel:
        raise HTTPException(status_code=400, detail="I and J are required.")
    return await generate_tile_feature_info(
        mda, _strip_layer_prefix(layer, prefix), tile, pixel, duration,
        time_str=params.get("TIME"), info_format=info_format, layer_title=layer,
        max_zoom=RenderOptions.from_config().wmts_max_zoom,
    )


async def _handle_wmts_get_tile(
    mda, params: dict, prefix: str, duration: timedelta, request: Request,
) -> Response:
    """Parse WMTS KVP GetTile parameters and dispatch to generate_tile."""
    tile, layer = _wmts_kvp_tile(params)
    layer = _strip_layer_prefix(layer, prefix)
    return await _dispatch_get_tile(mda, layer, tile, params, duration, request)


async def _dispatch_get_tile(
    mda, layer: str, tile: TileCoord, params: dict, duration: timedelta, request: Request,
) -> Response:
    """Call generate_tile with request-derived format and the config-sourced render options."""
    return await generate_tile(
        mda, layer, tile, duration,
        time_str=params.get("TIME"),
        fmt=format_from_params(params),
        options=RenderOptions.from_config(),
        range_header=request.headers.get("range"),
        client_gone=request.is_disconnected,
        if_none_match=request.headers.get("if-none-match"),
    )


def _duration(duration_str: str) -> timedelta:
    """Turn the duration prefix of the URL into a time window length, or answer 404 if it cannot be served."""
    allowed = get_allowed_durations()
    if allowed and duration_str not in allowed:
        raise HTTPException(status_code=404, detail="Unknown time window.")
    try:
        return parse_duration(duration_str)
    except OverflowError as exc:
        raise HTTPException(status_code=404, detail="Unknown time window.") from exc


def _uppercase_params(request: Request) -> dict[str, str]:
    """Return query parameters with keys uppercased for case-insensitive WMS/WMTS dispatch."""
    return {k.upper(): v for k, v in request.query_params.items()}


def _strip_layer_prefix(layer: str, prefix: str) -> str:
    """Strip a known prefix from a client-supplied layer name."""
    if prefix and layer.startswith(prefix):
        return layer[len(prefix):]
    return layer


def _wms_exception(msg: str, code: str | None = None) -> Response:
    """Return a WMS 1.3.0 ServiceException response."""
    content = TEMPLATES.get_template("service_exception.xml.j2").render(msg=msg, code=code)
    return Response(content=content, media_type="text/xml", status_code=400)
