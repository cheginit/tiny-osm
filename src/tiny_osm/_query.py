"""Bounding-box tiling and Overpass QL query building."""

from __future__ import annotations

import datetime as dt
import math
from typing import TYPE_CHECKING

from tiny_osm.exceptions import ValidationError

if TYPE_CHECKING:
    from collections.abc import Sequence

OVERPASS_SERVER_TIMEOUT = 180  # seconds the server spends executing the query
_MAX_QUERY_AREA_M2 = 50_000 * 50_000  # 2 500 km²
# Overpass holds no history before this; an earlier date silently returns this state.
_HISTORY_START = dt.datetime(2012, 9, 12, 6, 55, tzinfo=dt.UTC)


def overpass_date(value: str | dt.date) -> str:
    """Return *value* as Overpass's ``YYYY-MM-DDThh:mm:ssZ``; a time without a zone is UTC."""
    if isinstance(value, str):
        try:
            value = dt.datetime.fromisoformat(value)
        except ValueError:
            msg = f"date must be an ISO 8601 date or date and time, got {value!r}"
            raise ValidationError(msg) from None
    if not isinstance(value, dt.date):  # pyright: ignore[reportUnnecessaryIsInstance] - untyped callers
        msg = f"date must be a string, date, or datetime, got {type(value).__name__}"
        raise ValidationError(msg)
    if not isinstance(value, dt.datetime):
        value = dt.datetime.combine(value, dt.time())
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.UTC)
    value = value.astimezone(dt.UTC)
    if not _HISTORY_START <= value <= dt.datetime.now(dt.UTC):
        msg = f"date must lie between {_HISTORY_START:%Y-%m-%dT%H:%M:%SZ} and now, got {value}"
        raise ValidationError(msg)
    return f"{value:%Y-%m-%dT%H:%M:%SZ}"


def _bbox_area_m2(left: float, bottom: float, right: float, top: float) -> float:
    """Upper bound on the bbox area: its width taken at the latitude nearest the equator.

    Any n x n tile of the box then has at most a 1/n² share of this bound.
    """
    widest = 0.0 if bottom <= 0 <= top else min(abs(bottom), abs(top))
    lat_m = (top - bottom) * 111_320.0
    lon_m = (right - left) * 111_320.0 * math.cos(math.radians(widest))
    return abs(lat_m * lon_m)


def subdivide_bbox(
    left: float, bottom: float, right: float, top: float
) -> list[tuple[float, float, float, float]]:
    """Split bbox into an nxn grid if it exceeds _MAX_QUERY_AREA_M2."""
    area = _bbox_area_m2(left, bottom, right, top)
    if area <= _MAX_QUERY_AREA_M2:
        return [(left, bottom, right, top)]
    n = math.ceil(math.sqrt(area / _MAX_QUERY_AREA_M2))
    # The last edge is the bbox's own, so float steps cannot overshoot it (past 180).
    xs = [left + i * (right - left) / n for i in range(n)] + [right]
    ys = [bottom + j * (top - bottom) / n for j in range(n)] + [top]
    return [(xs[i], ys[j], xs[i + 1], ys[j + 1]) for i in range(n) for j in range(n)]


def validate_bbox(left: float, bottom: float, right: float, top: float) -> None:
    """Validate that the bbox is a well-formed WGS84 bounding box."""
    if not all(math.isfinite(v) for v in (left, bottom, right, top)):
        msg = f"bbox values must be finite, got {(left, bottom, right, top)}"
        raise ValidationError(msg)
    if not -180 <= left <= 180 or not -180 <= right <= 180:
        msg = f"left and right must be longitudes in [-180, 180], got {left} and {right}"
        raise ValidationError(msg)
    if not -90 <= bottom <= 90 or not -90 <= top <= 90:
        msg = f"bottom and top must be latitudes in [-90, 90], got {bottom} and {top}"
        raise ValidationError(msg)
    if left >= right:
        msg = f"left ({left}) must be less than right ({right})"
        raise ValidationError(msg)
    if bottom >= top:
        msg = f"bottom ({bottom}) must be less than top ({top})"
        raise ValidationError(msg)


def build_overpass_query(
    left: float,
    bottom: float,
    right: float,
    top: float,
    osm_filters: Sequence[str],
    *,
    include_nodes: bool = False,
    date: str | None = None,
) -> str:
    """Build one query for the union of *osm_filters*; *date* is an :func:`overpass_date` string."""
    bbox_str = f"{bottom},{left},{top},{right}"
    settings = f"[out:json][timeout:{OVERPASS_SERVER_TIMEOUT}]"
    if date is not None:
        settings += f'[date:"{date}"]'
    # `out geom;` embeds coordinates inline, so no node recursion is needed.
    types = ("node", "way", "relation") if include_nodes else ("way", "relation")
    statements = "".join(f"{t}{f}({bbox_str});" for t in types for f in osm_filters)
    return f"{settings};({statements});out geom;"
