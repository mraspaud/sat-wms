"""Logging set-up of the server."""
import logging
import time

from sat_wms.config import config

_FORMAT = "%(asctime)sZ %(levelname)s %(name)s %(message)s"


def configure_logging() -> None:
    """Show the log of the server on standard error, each line with its UTC time.

    A plain ``uvicorn sat_wms.app:app`` only sets up uvicorn's own loggers, which would leave the
    request log of the server (with its timings) and its warnings unseen. Nothing is done when
    logging has been set up already, for the ``sat_wms`` loggers or at the root (for example
    with uvicorn's ``--log-config``).
    """
    logger = logging.getLogger("sat_wms")
    if logger.handlers or logger.level != logging.NOTSET or logging.getLogger().handlers:
        return
    handler = logging.StreamHandler()
    formatter = logging.Formatter(_FORMAT, datefmt="%Y-%m-%dT%H:%M:%S")
    formatter.converter = time.gmtime
    handler.setFormatter(formatter)
    logger.addHandler(handler)
    logger.setLevel(str(config.get("log_level")).upper())
    logger.propagate = False
