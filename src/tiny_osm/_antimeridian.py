"""Cutting ways and relations at the antimeridian (RFC 7946 section 3.1.9).

A way or relation whose longitudes jump by more than 180 degrees is cut at x = 180 and
returned as a MultiLineString or MultiPolygon.
"""

# pyright: reportPrivateUsage=false, reportUnusedFunction=false, reportUnusedClass=false

from __future__ import annotations

from collections import Counter
from itertools import pairwise
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Sequence

from tiny_osm._fill import _EvenOdd, _node, _polygon_geometry
from tiny_osm._grid import _grid_way, _Point, _Ring
from tiny_osm._logging import logger
from tiny_osm._stitch import _assemble_rings


def _jumps(points: Sequence[Sequence[float]], half_turn: float) -> bool:
    """Whether consecutive longitudes jump by more than *half_turn*, 180 degrees in its units."""
    # The span rules out nearly every way, and a plain loop finds it fastest.
    low = high = points[0][0]
    for x, _ in points:
        if x < low:
            low = x
        elif x > high:
            high = x
    return high - low > half_turn and any(abs(q[0] - p[0]) > half_turn for p, q in pairwise(points))


# 180 degrees of longitude in grid units.
_HALF_TURN = 1_800_000_000


def _on_meridian(p: _Point, q: _Point) -> _Point:
    """Where edge *p*-*q* crosses x = 180 degrees, rounded half up to the grid."""
    (x0, y0), (x1, y1) = sorted((p, q))
    num, den = (y1 - y0) * (_HALF_TURN - x0), x1 - x0
    return _HALF_TURN, y0 + (2 * num + den) // (2 * den)


def _cut_line(coords: list[list[float]]) -> list[list[list[float]]]:
    """*coords* cut at the antimeridian where longitudes jump, per RFC 7946 section 3.1.9.

    Both parts end at the crossing, with its latitude rounded to the OSM grid as an area's
    cut rounds it (see `_on_meridian`), whichever way the line runs.
    """
    parts = [[coords[0]]]
    for (x0, y0), (x1, y1) in pairwise(coords):
        if abs(x1 - x0) > 180:
            side = 180.0 if x0 > 0 else -180.0
            a, b = (
                (x + 2 * _HALF_TURN if x < 0 else x, y) for x, y in _grid_way([[x0, y0], [x1, y1]])
            )
            # Ends both on the meridian join along it.
            y = (_on_meridian(a, b)[1] if a[0] != b[0] else b[1]) / 1e7
            if parts[-1][-1] != [side, y]:
                parts[-1].append([side, y])
            parts.append([[-side, y]])
        if parts[-1][-1] != [x1, y1]:
            parts[-1].append([x1, y1])
    return [part for part in parts if len(part) > 1]


def _cut_meridian(*roles: list[_Ring]) -> int | None:
    """The longitude to cut the ways of *roles* at, or None when none jumps or no gap is left.

    The cut lies in the widest gap, the westmost on a tie, between the longitudes that
    edges span, where an edge that jumps spans the short way across +/-180.  An edge
    given an even number of times in one role cancels and spans nothing.
    """
    if not any(_jumps(way, _HALF_TURN) for ways in roles for way in ways):
        return None
    counts: Counter[tuple[int, _Point, _Point]] = Counter(
        (i, min(p, q), max(p, q))
        for i, ways in enumerate(roles)
        for way in ways
        for p, q in pairwise(way)
    )
    spans: list[tuple[int, int]] = []
    for (_, (x0, _), (x1, _)), count in counts.items():
        if count % 2 == 0:
            continue
        low, high = min(x0, x1), max(x0, x1)
        if high - low > _HALF_TURN:
            spans += [(-_HALF_TURN, low), (high, _HALF_TURN)]
        else:
            spans.append((low, high))
    if not spans:
        return None
    spans.sort()
    reach, gap, cut = spans[0][1], 0, None
    for low, high in spans:
        if low - reach > gap:
            gap, cut = low - reach, (reach + low + 1) // 2
        reach = max(reach, high)
    if cut is None:
        logger.debug("ways that cover every longitude stay uncut at the antimeridian")
    return cut


def _east_of_180(*roles: list[_Ring]) -> list[list[_Ring]]:
    """The ways of each role with every longitude west of the cut meridian moved 360 degrees east.

    The ways then run unbroken across the antimeridian, at x = 180 degrees, and no ring
    splits at the cut.  With no cut, the ways stay as given.
    """
    if (cut := _cut_meridian(*roles)) is None:
        return list(roles)
    return [
        [[(x + 2 * _HALF_TURN if x < cut else x, y) for x, y in way] for way in ways]
        for ways in roles
    ]


def _clipped(ring: _Ring, *, east: bool) -> _Ring:
    """Closed *ring* clipped to the west or *east* of x = 180 degrees, moved into [-180, 180].

    Sutherland and Hodgman (1974): where the ring leaves the side and comes back, an edge
    along the meridian joins the two points, and the even-odd fill cancels those that
    overlap.
    """
    out: _Ring = []
    for p, q in pairwise(ring):
        if (p[0] >= _HALF_TURN) if east else (p[0] <= _HALF_TURN):
            out.append(p)
        if (p[0] - _HALF_TURN) * (q[0] - _HALF_TURN) < 0:
            out.append(_on_meridian(p, q))
    shift = 2 * _HALF_TURN if east else 0
    return [(x - shift, y) for x, y in [*out, *out[:1]]]


def _cut_polygons(rings: list[_Ring], relation_id: int) -> list[list[_Ring]]:
    """The even-odd fill of *rings*, cut at x = 180 degrees per RFC 7946 section 3.1.9.

    Every ring counts as an outer ring, so shells and holes of a fill keep their parity.
    """
    ways = [
        part
        for ring in rings
        for east in (False, True)
        if len(part := _clipped(ring, east=east)) > 3
    ]
    noded, apart = _node(ways, len(ways))
    if not (outers := _assemble_rings(noded, relation_id, "outer", log=False)):
        return []
    return _EvenOdd(outers, [], relation_id, apart=apart).polygons()


def _cut_way(coords: list[list[float]], way_id: int, *, area: bool) -> dict[str, Any] | None:
    """The geometry of a way whose longitudes jump, cut at the antimeridian."""
    if area:
        return _polygon_geometry(_cut_polygons(_east_of_180([_grid_way(coords)])[0], way_id))
    parts = _cut_line(coords)
    return {"type": "MultiLineString", "coordinates": parts} if parts else None
