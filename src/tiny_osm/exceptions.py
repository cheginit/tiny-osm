"""Exceptions for tiny_osm."""

from __future__ import annotations

__all__ = ["OverpassError", "ValidationError"]


class OverpassError(RuntimeError):
    """Raised when all Overpass API mirrors fail to return a response."""

    def __init__(self) -> None:
        super().__init__("All Overpass mirrors failed.")


class ValidationError(ValueError):
    """Raised when an argument to :func:`tiny_osm.fetch` is invalid."""
