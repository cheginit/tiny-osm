"""Exceptions for tiny_osm."""

from __future__ import annotations

__all__ = ["OverpassError", "OvertureError", "ValidationError"]


class OverpassError(RuntimeError):
    """Raised when no Overpass API mirror returns a usable answer.

    The message ends with the last failure, such as the HTTP status of a rejected query.
    """

    def __init__(self, detail: str | None = None) -> None:
        msg = "All Overpass mirrors failed."
        super().__init__(msg if detail is None else f"{msg} Last failure: {detail}")


class OvertureError(RuntimeError):
    """Raised when Overture Maps' release catalog, file index, or data files cannot be read.

    The message names the release, when known, and ends with the failure.
    """


class ValidationError(ValueError):
    """Raised when an argument to :func:`tiny_osm.fetch` is invalid."""
