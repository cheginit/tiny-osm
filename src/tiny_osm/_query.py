"""Bounding-box tiling and Overpass QL query building."""

from __future__ import annotations

import datetime as dt
import math
import re
from typing import TYPE_CHECKING

from tiny_osm.exceptions import ValidationError

if TYPE_CHECKING:
    from collections.abc import Sequence

OVERPASS_SERVER_TIMEOUT = 180  # seconds the server spends executing the query
_MAX_QUERY_AREA_M2 = 50_000 * 50_000  # 2 500 km²
# Overpass holds no history before this; an earlier date silently returns this state.
_HISTORY_START = dt.datetime(2012, 9, 12, 6, 55, tzinfo=dt.UTC)
OVERTURE_RELEASE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\.[0-9]+")  # such as 2026-12-16.0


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


def _bbox_size_m(left: float, bottom: float, right: float, top: float) -> tuple[float, float]:
    """Upper bounds on the bbox width and height in meters, the width at the latitude nearest the equator.

    Any nx by ny tile of the box then has at most a 1/(nx ny) share of their product.
    """
    widest = 0.0 if bottom <= 0 <= top else min(abs(bottom), abs(top))
    width = abs(right - left) * 111_320.0 * math.cos(math.radians(widest))
    return width, abs(top - bottom) * 111_320.0


def subdivide_bbox(
    left: float, bottom: float, right: float, top: float
) -> list[tuple[float, float, float, float]]:
    """Split bbox into the fewest tiles of at most _MAX_QUERY_AREA_M2, the squarest on a tie.

    The edges between tiles are rounded to 6 decimals.
    """
    width, height = _bbox_size_m(left, bottom, right, top)
    area = width * height
    if area <= _MAX_QUERY_AREA_M2:
        return [(left, bottom, right, top)]
    # A box an exact multiple of the cap can compute a hair over it; such a tile counts.
    share = area / _MAX_QUERY_AREA_M2 * (1 - 1e-9)
    best: tuple[int, float, int, int] | None = None
    for nx in range(1, math.ceil(share) + 1):
        ny = math.ceil(share / nx)
        tile_w, tile_h = width / nx, height / ny
        option = (nx * ny, max(tile_w / tile_h, tile_h / tile_w), nx, ny)
        best = option if best is None else min(best, option)
    assert best is not None  # noqa: S101 - the loop runs at least once
    _, _, nx, ny = best
    # The last edge is the bbox's own, so float steps cannot overshoot it (past 180).
    xs = [left, *(round(left + i * (right - left) / nx, 6) for i in range(1, nx)), right]
    ys = [bottom, *(round(bottom + j * (top - bottom) / ny, 6) for j in range(1, ny)), top]
    return [(xs[i], ys[j], xs[i + 1], ys[j + 1]) for i in range(nx) for j in range(ny)]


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
    node_ids: bool = False,
    date: str | None = None,
) -> str:
    """Build one query for the union of *osm_filters*; *date* is an :func:`overpass_date` string.

    Ways list their node ids only with *node_ids*: ``out tags geom`` leaves them out, 15%
    of a highway answer.  Relations keep ``out geom``, since ``tags`` drops their members.
    """
    bbox_str = f"{bottom},{left},{top},{right}"
    settings = f"[out:json][timeout:{OVERPASS_SERVER_TIMEOUT}]"
    if date is not None:
        settings += f'[date:"{date}"]'
    # `geom` embeds coordinates inline, so no node recursion is needed.
    types = ("node", "way", "relation") if include_nodes else ("way", "relation")
    sets = "".join(
        f"({''.join(f'{t}{f}({bbox_str});' for f in osm_filters)})->.{t[0]};" for t in types
    )
    outs = "".join(
        f".{t[0]} out {'tags geom' if t == 'way' and not node_ids else 'geom'};" for t in types
    )
    return f"{settings};{sets}{outs}"
