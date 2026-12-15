"""Multipolygon assembly checked against an answer drawn before its members.

Each case draws a valid region R with shapely on the 1e-7 degree grid, cuts its rings
into the outer and inner member ways of a relation, and then changes the members only
in ways D-03 says leave the fill alone: rings split at random vertices, including
vertices added inside straight edges; ways reversed, joined end to start, and shuffled;
paths given twice in one role, as two ways or as one way out and back; and spurs and
stray paths on no cycle.  About a quarter of the cases move R across the antimeridian,
where the answer is R cut at 180 degrees.  The output must be valid and cover R
exactly.  The module takes nothing from ``tiny_osm`` but the converter, so a stitching
defect cannot reach the answer.

``TINY_OSM_REFERENCE_CASES`` sets the number of cases, 400 by default.  Raise it for a
long local campaign: ``TINY_OSM_REFERENCE_CASES=100000 pixi r -e test315 pytest
tests/test_reference_fill.py``.
"""

from __future__ import annotations

import math
import os
import random
from itertools import pairwise
from typing import Any

import pytest
import shapely
from shapely.geometry import LineString, MultiPolygon, Point, Polygon, box

from tiny_osm._geojson import elements_to_features

_CASES = int(os.environ.get("TINY_OSM_REFERENCE_CASES", "400"))
_CHUNK = 50
_HALF_TURN = 180 * 10**7  # 180 degrees in grid units

_Point = tuple[int, int]
_Members = list[tuple[str, list[_Point]]]


# ---------------------------------------------------------------------------
# The answer: a valid region on the grid
# ---------------------------------------------------------------------------


def _diamond(x: int, y: int, r: int) -> Polygon:
    return Polygon([(x - r, y), (x, y - r), (x + r, y), (x, y + r)])


def _triangle(rng: random.Random, size: int) -> Polygon:
    while True:
        corners = [(rng.randint(0, 2 * size), rng.randint(0, 2 * size)) for _ in range(3)]
        if (triangle := Polygon(corners)).area > 0:
            return triangle


def _piece(rng: random.Random, size: int) -> Polygon | MultiPolygon:
    """A random shape on the grid near the origin.

    A rectangle, right triangle, or diamond with even coordinates; two of them that touch
    at a corner; a frame with an island, which may hold a hole, in its hole; or a triangle with any corners.
    """
    x, y = 2 * rng.randint(0, size), 2 * rng.randint(0, size)
    w, h = 2 * rng.randint(1, max(1, size // 2)), 2 * rng.randint(1, max(1, size // 2))
    kind = rng.random()
    if kind < 0.3:
        return box(x, y, x + w, y + h)
    if kind < 0.5:
        sx, sy = rng.choice([-1, 1]), rng.choice([-1, 1])
        return Polygon([(x, y), (x + sx * w, y), (x, y + sy * w)])
    if kind < 0.6:
        return _diamond(x, y, w)
    if kind < 0.8:
        if kind < 0.7:
            pair = [_diamond(x, y, w), _diamond(x + 2 * w, y, w)]
        else:
            pair = [box(x, y, x + w, y + w), box(x + w, y + w, x + 2 * w, y + 2 * w)]
        return MultiPolygon(pair)
    if kind < 0.9:
        r = rng.choice([6, 8])
        frame = box(x - r, y - r, x + r, y + r) - box(x - r + 2, y - r + 2, x + r - 2, y + r - 2)
        island = box(x - 2, y - 2, x + 2, y + 2) if r == 6 else _diamond(x, y, 4)
        return frame | (island if rng.random() < 0.5 else island - box(x - 1, y - 1, x + 1, y + 1))
    return _triangle(rng, size)


def _region(rng: random.Random) -> Polygon | MultiPolygon:
    """A random valid region, the overlay of random pieces snap rounded to the grid."""
    while True:
        size = rng.randint(3, 8)
        region = _piece(rng, size)
        for _ in range(rng.randint(1, 7)):
            op = rng.choice(
                [shapely.union, shapely.union, shapely.difference, shapely.symmetric_difference]
            )
            region = op(region, _piece(rng, size), grid_size=1)
            # Snap rounding can collapse parts into lines and points.
            region = shapely.union_all(
                [g for g in shapely.get_parts(region) if g.geom_type == "Polygon"], grid_size=1
            )
        region = shapely.normalize(region)
        if region.is_empty or region.geom_type not in ("Polygon", "MultiPolygon"):
            continue
        coords = shapely.get_coordinates(region)
        assert (coords == coords.round()).all(), region.wkt
        assert region.is_valid, region.wkt
        return region


def _ints(coords: Any) -> list[_Point]:
    return [(round(x), round(y)) for x, y in coords]


def _rings(region: Polygon | MultiPolygon) -> _Members:
    """The exterior rings of *region* as outer members and its interior rings as inner ones."""
    members: _Members = []
    for polygon in getattr(region, "geoms", [region]):
        members.append(("outer", _ints(polygon.exterior.coords)))
        members += [("inner", _ints(ring.coords)) for ring in polygon.interiors]
    return members


def _features(region: Polygon | MultiPolygon) -> set[str]:
    """The shapes of *region* that the campaign must reach."""
    found: set[str] = set()
    polygons = list(getattr(region, "geoms", [region]))
    if len(polygons) > 1:
        found.add("several shells")
    for i, polygon in enumerate(polygons):
        holes = list(polygon.interiors)
        if holes:
            found.add("hole")
        if any(polygon.exterior.intersects(h) for h in holes):
            found.add("hole touching its shell")
        if any(a.intersects(b) for k, a in enumerate(holes) for b in holes[k + 1 :]):
            found.add("holes touching")
        for j, other in enumerate(polygons):
            if j != i and any(Polygon(h).contains(other) for h in holes):
                found.add("island in a hole")
                if other.interiors:
                    found.add("hole in an island")
            if j > i and polygon.exterior.intersects(other.exterior):
                found.add("shells touching")
    return found


# ---------------------------------------------------------------------------
# The members: the rings, changed in ways that keep the fill
# ---------------------------------------------------------------------------


def _with_stops(rng: random.Random, path: list[_Point]) -> list[_Point]:
    """*path* with a grid point added inside some of its edges."""
    out = path[:1]
    for (x0, y0), (x1, y1) in pairwise(path):
        steps = math.gcd(x1 - x0, y1 - y0)
        if steps > 1 and rng.random() < 0.3:
            k = rng.randint(1, steps - 1)
            out.append((x0 + k * (x1 - x0) // steps, y0 + k * (y1 - y0) // steps))
        out.append((x1, y1))
    return out


def _split(rng: random.Random, path: list[_Point]) -> list[list[_Point]]:
    """*path* cut at random vertices into ways, each reversed at random.

    A closed *path* first starts at a random vertex.
    """
    path = _with_stops(rng, path)
    if path[0] == path[-1]:
        start = rng.randrange(len(path) - 1)
        path = path[start:-1] + path[: start + 1]
    inside = range(1, len(path) - 1)
    cuts = sorted(rng.sample(inside, rng.randint(0, min(3, len(inside)))))
    ways = [path[a : b + 1] for a, b in pairwise([0, *cuts, len(path) - 1])]
    return [w[::-1] if rng.random() < 0.5 else w for w in ways]


def _walk(rng: random.Random, start: _Point, steps: int) -> list[_Point]:
    path = [start]
    for _ in range(steps):
        x, y = path[-1]
        dx, dy = 0, 0
        while (dx, dy) == (0, 0):
            dx, dy = rng.randint(-4, 4), rng.randint(-4, 4)
        path.append((x + dx, y + dy))
    return path


def _doubled(rng: random.Random, rings: _Members) -> list[_Point]:
    """A random path, or a stretch of a ring, to give twice in one role."""
    if rng.random() < 0.5:
        _, ring = rng.choice(rings)
        start = rng.randrange(len(ring) - 1)
        return ring[start : start + rng.randint(2, len(ring) - start)]
    x, y = rng.choice(rings)[1][0]
    return _walk(rng, (x + rng.randint(-3, 3), y + rng.randint(-3, 3)), rng.randint(1, 4))


def _near(rng: random.Random, line: LineString) -> _Point:
    """The grid point nearest a random point of *line*."""
    x, y = shapely.get_coordinates(line.interpolate(rng.uniform(0, line.length)))[0]
    return round(x), round(y)


def _components(lines: list[LineString]) -> list[int]:
    root = list(range(len(lines)))

    def find(i: int) -> int:
        while root[i] != i:
            i = root[i]
        return i

    for i, a in enumerate(lines):
        for j in range(i):
            if a.intersects(lines[j]):
                root[find(i)] = find(j)
    return [find(i) for i in range(len(lines))]


def _bridge(rng: random.Random, lines: list[LineString]) -> list[_Point] | None:
    """A path whose edges lie on no cycle with *lines*: a spur, a stray path, or a loose one.

    It meets *lines* only at its ends, and its two ends meet parts of *lines* that no
    path joins yet.
    """
    for _ in range(20):
        line = rng.choice(lines)
        anchor = _near(rng, line)
        if rng.random() < 0.3:
            anchor = (anchor[0] + rng.randint(-3, 3), anchor[1] + rng.randint(-3, 3))
        path = _walk(rng, anchor, rng.randint(1, 3))
        if rng.random() < 0.3:
            path.append(_near(rng, rng.choice(lines)))
        new = LineString(path)
        ends = {path[0], path[-1]}
        if len(set(path)) < len(path) or not new.is_simple:
            continue
        meets = [new.intersection(old) for old in lines]
        if any(
            not m.is_empty
            and (
                m.geom_type not in ("Point", "MultiPoint")
                or set(map(tuple, shapely.get_coordinates(m).tolist())) - ends
            )
            for m in meets
        ):
            continue
        roots = _components(lines)
        touched = [
            {roots[i] for i, old in enumerate(lines) if old.intersects(Point(end))}
            for end in (path[0], path[-1])
        ]
        if touched[0] & touched[1]:
            continue
        return path
    return None


def _joined(rng: random.Random, members: _Members) -> _Members:
    """*members* with some pairs of ways of one role that meet end to start made one way."""
    members = members[:]
    for _ in range(rng.randint(0, 3)):
        pairs = [
            (i, j)
            for i, (role, way) in enumerate(members)
            for j, (other, after) in enumerate(members)
            if i != j and role == other and way[-1] == after[0]
        ]
        if not pairs:
            break
        i, j = rng.choice(pairs)
        members[i] = (members[i][0], members[i][1] + members[j][1][1:])
        del members[j]
    return members


def _members(rng: random.Random, rings: _Members) -> _Members:
    """The ways of *rings*, split, reversed, padded, joined, and shuffled."""
    members: _Members = [(role, way) for role, ring in rings for way in _split(rng, ring)]
    for _ in range(rng.choice([0, 0, 1, 2])):
        role, path = rng.choice(["outer", "inner"]), _doubled(rng, rings)
        if rng.random() < 0.3:
            members += [(role, way) for way in _split(rng, path + path[-2::-1])]
        else:
            members += [(role, way) for _ in range(2) for way in _split(rng, path)]
    for role in ("outer", "inner"):
        lines = [LineString(ring) for r, ring in rings if r == role]
        for _ in range(rng.choice([0, 0, 1, 2]) if lines else 0):
            if (path := _bridge(rng, lines)) is not None:
                lines.append(LineString(path))
                members += [(role, way) for way in _split(rng, path)]
    members = _joined(rng, members)
    rng.shuffle(members)
    return members


# ---------------------------------------------------------------------------
# The check
# ---------------------------------------------------------------------------


def _relation(members: _Members, shift: _Point, *, wrap: bool) -> dict[str, Any]:
    """A relation of *members* moved by *shift* grid units, wrapped at 180 degrees."""

    def lon(x: int) -> float:
        x += shift[0]
        return (x - 2 * _HALF_TURN if wrap and x > _HALF_TURN else x) / 1e7

    return {
        "type": "relation",
        "id": 1,
        "tags": {"type": "multipolygon"},
        "members": [
            {
                "type": "way",
                "ref": i,
                "role": role,
                "geometry": [{"lon": lon(x), "lat": (y + shift[1]) / 1e7} for x, y in way],
            }
            for i, (role, way) in enumerate(members)
        ],
    }


def _convert(relation: dict[str, Any]) -> list[list[list[_Point]]]:
    """The polygons the converter makes of *relation*, in grid units."""
    features = elements_to_features([{"elements": [relation]}])["features"]
    assert len(features) == 1, "the relation converts to no feature"
    geometry = features[0]["geometry"]
    polygons = geometry["coordinates"]
    if geometry["type"] == "Polygon":
        polygons = [polygons]
    else:
        assert geometry["type"] == "MultiPolygon", geometry["type"]
    return [
        [[(round(x * 1e7), round(y * 1e7)) for x, y in ring] for ring in polygon]
        for polygon in polygons
    ]


def _check(region: Polygon | MultiPolygon, members: _Members, shift: _Point, *, wrap: bool):
    """Assert that *members*, moved by *shift*, convert to *region* moved by *shift*.

    With *wrap*, *region* straddles 180 degrees, and each output part must lie on one
    side of it.
    """
    polygons = _convert(_relation(members, shift, wrap=wrap))
    got = MultiPolygon([(p[0], p[1:]) for p in polygons])
    assert got.is_valid, shapely.is_valid_reason(got)
    if wrap:
        for polygon in polygons:
            xs = {x for ring in polygon for x, _ in ring}
            assert min(xs) >= 0 or max(xs) <= 0, "a part spans the antimeridian"

    def unwrapped(ring: list[_Point]) -> list[tuple[int, int]]:
        return [
            ((x + 2 * _HALF_TURN if wrap and x < 0 else x) - shift[0], y - shift[1])
            for x, y in ring
        ]

    local = [Polygon(unwrapped(p[0]), [unwrapped(r) for r in p[1:]]) for p in polygons]
    diff = shapely.symmetric_difference(shapely.union_all(local), region)
    assert diff.area == 0, f"off by {diff.area} square units: {diff.wkt}"


def _on_grid(region: Polygon | MultiPolygon, c: int) -> bool:
    """Whether every edge of *region* that crosses x = *c* crosses it at a grid point."""
    return all(
        (c - x0) * (y1 - y0) % (x1 - x0) == 0
        for _, ring in _rings(region)
        for (x0, y0), (x1, y1) in pairwise(ring)
        if min(x0, x1) < c < max(x0, x1)
    )


def _case(rng: random.Random) -> tuple[Polygon | MultiPolygon, _Members, _Point, bool]:
    """A region, its members, a shift into degrees, and whether it straddles 180 degrees."""
    region = _region(rng)
    members = _members(rng, _rings(region))
    # The output is on the grid, so the region crosses the cut meridian at grid points.
    cuts = [
        c
        for c in range(round(region.bounds[0]) + 1, round(region.bounds[2]))
        if _on_grid(region, c)
    ]
    wrap = bool(cuts) and rng.random() < 0.25
    if wrap:
        shift = (_HALF_TURN - rng.choice(cuts), rng.randint(-80, 80) * 10**7)
    else:
        shift = (rng.randint(-170, 170) * 10**7, rng.randint(-80, 80) * 10**7)
    return region, members, shift, wrap


@pytest.mark.parametrize("seed", range(max(1, _CASES // _CHUNK)))
def test_random_regions_convert_to_themselves(seed):
    rng = random.Random(seed)
    for case in range(_CHUNK):
        region, members, shift, wrap = _case(rng)
        try:
            _check(region, members, shift, wrap=wrap)
        except AssertionError as e:
            e.add_note(f"seed {seed}, case {case}: {region.wkt}, shift {shift}, members {members}")
            raise


def test_campaign_draws_every_shape():
    rng = random.Random(0)
    found: set[str] = set()
    for _ in range(_CHUNK * 4):
        found |= _features(_case(rng)[0])
    assert found == {
        "several shells",
        "hole",
        "hole touching its shell",
        "holes touching",
        "island in a hole",
        "hole in an island",
        "shells touching",
    }


@pytest.mark.xfail(
    strict=True, reason="D-03: an area cut at 180 degrees rounds an off-grid crossing to the grid"
)
def test_cut_at_an_off_grid_crossing_matches_the_region():
    region = Polygon([(0, 0), (2, 0), (0, 1)])
    _check(region, _rings(region), (_HALF_TURN - 1, 0), wrap=True)
