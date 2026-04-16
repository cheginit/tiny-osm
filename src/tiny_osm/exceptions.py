"""Exceptions for tiny_osm."""

from __future__ import annotations

__all__ = ["OverpassError"]


class OverpassError(RuntimeError):
    """Raised when all Overpass API mirrors fail to return a response."""

    def __init__(self) -> None:
        super().__init__("All Overpass mirrors failed.")
