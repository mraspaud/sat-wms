"""The credit lines data providers ask for, by platform.

The ``credits`` setting maps platform names, which may hold the wildcards of file names
(``Sentinel-1*``, ``*`` for all), to the text to show. ``{year}`` in a text stands for the year of
acquisition.
"""
import json
import logging
from fnmatch import fnmatchcase

from sat_wms.config import config

logger = logging.getLogger(__name__)

_SEPARATOR = " | "


def credit_of(platform_name: str | None, time) -> str | None:
    """Credit to show with a scene of the platform taken at that time, or None when there is none."""
    by_platform = _configured()
    name = platform_name or ""
    text = by_platform.get(name) if name in by_platform else _first_fitting(by_platform, name)
    return _with_year(text, str(time.year)) if text else None


def credits_of_layer(start_time, end_time) -> str | None:
    """Every configured credit, for the years a layer spans, or None when there is none."""
    years = str(start_time.year) if start_time.year == end_time.year else f"{start_time.year}-{end_time.year}"
    texts = list(dict.fromkeys(_with_year(text, years) for text in _configured().values() if text))
    return _SEPARATOR.join(texts) or None


def _configured() -> dict:
    by_platform = config.get("credits", None) or {}
    if isinstance(by_platform, str):  # from the environment: a JSON object
        try:
            by_platform = json.loads(by_platform)
        except ValueError:
            by_platform = None
    if not isinstance(by_platform, dict):
        logger.warning("The credits setting is not a mapping from platform names to texts; no credit is shown.")
        return {}
    return {str(pattern): str(text or "") for pattern, text in by_platform.items()}


def _first_fitting(by_platform: dict, name: str) -> str | None:
    # The most specific pattern first: the longest, so that "*" comes last.
    for pattern in sorted(by_platform, key=len, reverse=True):
        if fnmatchcase(name, pattern):
            return by_platform[pattern]
    return None


def _with_year(text: str, years: str) -> str:
    return text.replace("{year}", years)
