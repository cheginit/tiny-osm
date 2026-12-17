"""TinyOSM: Fetch OpenStreetMap data for a bounding box."""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version

from tiny_osm import exceptions
from tiny_osm._logging import configure_logger
from tiny_osm.exceptions import OverpassError, OvertureError, ValidationError
from tiny_osm.osm_fetch import OSMFilters, fetch

try:
    __version__ = version("tiny_osm")
except PackageNotFoundError:
    __version__ = "999"

__all__ = [
    "OSMFilters",
    "OverpassError",
    "OvertureError",
    "ValidationError",
    "__version__",
    "configure_logger",
    "exceptions",
    "fetch",
]
