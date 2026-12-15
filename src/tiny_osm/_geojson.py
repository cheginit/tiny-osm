"""Convert Overpass API responses into GeoJSON Features.

The Overpass queries built by :mod:`tiny_osm._query` use ``out geom`` (``out tags
geom`` for ways without node ids), so every way and every relation member already
carries its lat/lon coordinates inline - no secondary node-ID lookup is needed.

This module turns that raw response stream into a valid GeoJSON
``FeatureCollection`` dict that can be fed directly to
``geopandas.GeoDataFrame.from_features`` without any post-processing.
Responses from multiple tile/layer queries are deduplicated by
``(type, id)`` in a single pass, so callers can pass the full list of
per-query responses straight through.

Geometry rules
--------------
* ``node`` elements become ``Point`` features **only if they carry tags**.
  Untagged nodes that appear in Overpass responses are orphan geometry
  primitives and are silently dropped.
* ``way`` elements become ``LineString`` features, unless the way is
  closed and its tags mark it as an area (see :func:`_is_area`) - in
  which case it becomes a ``Polygon``.
* ``relation`` elements become ``Polygon`` or ``MultiPolygon`` features
  **only when ``type=multipolygon`` or ``type=boundary``**, whose ``outer`` and
  ``inner`` member ways bound an area.  Other relation types (routes, waterways,
  turn restrictions, …) are silently dropped.
* A way or relation whose longitudes jump by more than 180 degrees crosses the
  antimeridian and is cut there into a ``MultiLineString`` or ``MultiPolygon``
  (RFC 7946 section 3.1.9).
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from functools import cmp_to_key, partial
from heapq import heappop, heappush
from itertools import islice, pairwise, takewhile
from typing import TYPE_CHECKING, Any, TypeGuard

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Sequence

from tiny_osm._logging import logger

__all__ = ["FeatureMerger", "elements_to_features"]

# ---------------------------------------------------------------------------
# Tag heuristics
# ---------------------------------------------------------------------------

# How each key marks a closed way as an area: every value ("all"), only the listed values
# ("whitelist"), or every value but the listed ones ("blacklist"). From the
# polygon-features table that Overpass turbo and osmtogeojson use
# (github.com/tyrasd/osm-polygon-features), plus ``water`` and ``basin``, which tag water
# areas without ``natural`` or ``landuse``.
_POLYGON_RULES: dict[str, tuple[str, frozenset[str]]] = {
    **dict.fromkeys(
        (
            "amenity",
            "area",
            "area:highway",
            "basin",
            "boundary",
            "building",
            "building:part",
            "craft",
            "golf",
            "historic",
            "indoor",
            "landuse",
            "leisure",
            "military",
            "office",
            "place",
            "public_transport",
            "ruins",
            "shop",
            "tourism",
            "water",
        ),
        ("all", frozenset()),
    ),
    "aeroway": ("blacklist", frozenset({"taxiway"})),
    "barrier": (
        "whitelist",
        frozenset({"city_wall", "ditch", "hedge", "retaining_wall", "wall", "spikes"}),
    ),
    "highway": ("whitelist", frozenset({"services", "rest_area", "escape", "elevator"})),
    "man_made": ("blacklist", frozenset({"cutline", "embankment", "pipeline"})),
    "natural": ("blacklist", frozenset({"coastline", "cliff", "ridge", "arete", "tree_row"})),
    "power": ("whitelist", frozenset({"plant", "substation", "generator", "transformer"})),
    "railway": ("whitelist", frozenset({"station", "turntable", "roundhouse", "platform"})),
    "waterway": ("whitelist", frozenset({"riverbank", "dock", "boatyard", "dam"})),
}


def _is_area(tags: dict[str, str]) -> bool:
    """Return ``True`` if a closed way's tags imply a polygon geometry.

    ``area=no`` makes it a line; otherwise any tag that ``_POLYGON_RULES`` counts makes
    it a polygon, and a way with none stays a line.  A tag set to ``no`` counts for
    nothing, as in osmtogeojson.
    """
    if tags.get("area") == "no":
        return False
    for key, value in tags.items():
        if value != "no" and (rule := _POLYGON_RULES.get(key)) is not None:
            kind, values = rule
            if kind == "all" or (value in values) == (kind == "whitelist"):
                return True
    return False


_NUMBERS = (int, float)


def _is_point(p: Any) -> TypeGuard[dict[str, Any]]:
    """Return ``True`` for a node location inside WGS84's range; NaN fails both tests."""
    try:
        lon, lat = p["lon"], p["lat"]
    except (TypeError, KeyError):
        return False
    # type() keeps out booleans and every non-number before the range test.
    return (
        type(lon) in _NUMBERS and type(lat) in _NUMBERS and -180 <= lon <= 180 and -90 <= lat <= 90
    )


# ---------------------------------------------------------------------------
# Coordinate helpers
# ---------------------------------------------------------------------------


def _coords_from_geometry(geom: list[dict[str, float] | None]) -> list[list[float]]:
    """Convert Overpass ``[{lat, lon}, ...]`` to GeoJSON ``[[lon, lat], ...]``.

    Overpass sends ``null`` for a node it does not hold; such a geometry is incomplete,
    so it converts to no coordinates and its element or member is dropped. So does one
    with a coordinate outside WGS84's range, NaN included.
    """
    coords = [[p["lon"], p["lat"]] for p in geom if _is_point(p)]
    if len(coords) < len(geom):
        logger.debug("dropping a geometry with missing or invalid nodes")
        return []
    return coords


def _is_closed(coords: Sequence[Sequence[float]]) -> bool:
    """A ring needs at least 4 points (3 unique + closure) and equal endpoints."""
    return len(coords) >= 4 and coords[0] == coords[-1] and len({(x, y) for x, y in coords}) >= 3


def _make_feature(
    osm_type: str,
    osm_id: int,
    geometry: dict[str, Any],
    tags: dict[str, str],
) -> dict[str, Any]:
    """Assemble a GeoJSON Feature.

    The ``id`` is a string of the form ``"way/12345"`` so that identifiers
    remain unique across node/way/relation spaces.  Tags go directly into
    ``properties``; an ``osm_type`` key is added so downstream code can
    tell node-Points from way-LineStrings even after flattening into a
    GeoDataFrame.  ``osm_type`` and ``osm_id`` win over OSM tags of the same name.
    """
    return {
        "type": "Feature",
        "id": f"{osm_type}/{osm_id}",
        "geometry": geometry,
        # osm_nodes is reserved for include_node_ids, so an OSM tag of that name is dropped.
        "properties": {
            **{k: v for k, v in tags.items() if k != "osm_nodes"},
            "osm_type": osm_type,
            "osm_id": osm_id,
        },
    }


# ---------------------------------------------------------------------------
# Element converters
# ---------------------------------------------------------------------------


def _node_to_feature(node: dict[str, Any]) -> dict[str, Any] | None:
    tags = node.get("tags")
    if not tags:
        return None  # orphan member node - drop
    if not _is_point(node):
        return None
    return _make_feature(
        "node",
        node["id"],
        {"type": "Point", "coordinates": [node["lon"], node["lat"]]},
        tags,
    )


def _signed_area(ring: list[list[float]]) -> float:
    """Shoelace area of a closed ring, positive when it runs counterclockwise."""
    # Relative to the first vertex: products of raw lon/lat cancel below ~1e-12 deg².
    ox, oy = ring[0]
    terms = ((x0 - ox) * (y1 - oy) - (x1 - ox) * (y0 - oy) for (x0, y0), (x1, y1) in pairwise(ring))
    return sum(terms) / 2


def _wound(rings: list[list[list[float]]]) -> list[list[list[float]]]:
    """Polygon rings in RFC 7946 order: the shell counterclockwise, holes clockwise."""
    return [
        ring if (_signed_area(ring) > 0) == (i == 0) else ring[::-1] for i, ring in enumerate(rings)
    ]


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


# ---------------------------------------------------------------------------
# Multipolygon ring assembly
# ---------------------------------------------------------------------------

# Relations are assembled on the OSM grid of 1e-7 degrees, in integer units, where every
# predicate is exact.
_Point = tuple[int, int]
_Ring = list[_Point]


def _grid_way(coords: list[list[float]]) -> _Ring:
    """*coords* on the 1e-7 degree grid, in integer units.

    Overpass sends at most 7 decimals, which round back to the same floats.  Repeats that
    snapping makes split off as degenerate loops in `_split_at_repeats`.
    """
    return [(round(x * 1e7), round(y * 1e7)) for x, y in coords]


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


_Box = tuple[int, int, int, int]


def _split_at_repeats(ring: _Ring) -> list[_Ring]:
    """Split a closed chain that passes through a vertex twice into simple rings."""
    loops: list[_Ring] = []
    stack: _Ring = []
    position: dict[_Point, int] = {}
    for point in ring:
        if point in position:
            start = position[point]
            loops.append([*stack[start:], point])
            for p in stack[start + 1 :]:
                del position[p]
            del stack[start + 1 :]
        else:
            position[point] = len(stack)
            stack.append(point)
    return loops


def _loops(chain: _Ring) -> list[_Ring]:
    """Split closed *chain* at repeated vertices."""
    return [ring for ring in _split_at_repeats(chain) if _is_closed(ring)]


def _odd_edges(ways: list[_Ring]) -> list[_Ring]:
    """The edges that *ways* hold an odd number of times, once each, as ways.

    Edges given twice, by two ways or by one, cancel, as they do in the even-odd fill, so
    on noded ways (see `_node`) overlapping and repeated paths leave one edge set, however
    the members split them.
    """
    count = Counter((p, q) if p < q else (q, p) for way in ways for p, q in pairwise(way))
    odd: list[_Ring] = []
    for way in ways:
        chain = [way[0]]
        for p, q in pairwise(way):
            edge = (p, q) if p < q else (q, p)
            if p != q and count[edge] % 2:
                count[edge] = 0  # the first copy stands for the rest
                chain.append(q)
            elif p != q:
                odd += [chain] if len(chain) > 1 else []
                chain = [q]
        odd += [chain] if len(chain) > 1 else []
    return odd


def _pieces(ways: list[_Ring]) -> tuple[list[_Ring], set[_Point]]:
    """The odd edges of *ways* (see `_odd_edges`) cut at their junctions, and the junctions.

    A junction is a vertex with other than two edge ends.  A point repeated in a row counts
    once.
    """
    ways = [way for way in ways if len(way) > 1]
    ends = Counter(p for way in ways for p in (way[0], way[-1]))
    twos = [(p, q) if p < q else (q, p) for p, q in (way for way in ways if len(way) == 2)]
    if (
        len(set().union(*ways)) == sum(map(len, ways)) - 2 * len(ways) + len(ends)
        and all(way[0] != way[1] and way[-2] != way[-1] for way in ways)
        and all(len(way) > 3 or way[0] != way[-1] for way in ways)
        and len(set(twos)) == len(twos)
    ):
        # No point repeats but where ways end, and no way runs out and back over one edge, so
        # no edge repeats and only ends can be junctions.
        junction = {p for p, k in ends.items() if k != 2}
        pieces = ways
    else:
        ways = _odd_edges(ways)
        degree: Counter[_Point] = Counter()
        for way in ways:
            degree.update(way)
            degree.update(way[1:-1])
        junction = {p for p, d in degree.items() if d != 2}
        pieces = []
        for way in ways:
            start = 0
            for i in range(1, len(way) - 1) if not junction.isdisjoint(way[1:-1]) else ():
                if way[i] in junction:
                    pieces.append(way[start : i + 1])
                    start = i
            pieces.append(way[start:])
    return pieces, junction


def _paths(ways: list[_Ring]) -> tuple[list[_Ring], list[_Ring]]:
    """The edges of *ways* as paths between junctions, and as cycles through none."""
    pieces, junction = _pieces(ways)
    # End 2 * i is the start of piece i and 2 * i + 1 its end; two meet at each other vertex.
    meet: dict[_Point, list[int]] = defaultdict(list)
    for i, piece in enumerate(pieces):
        for e, p in ((2 * i, piece[0]), (2 * i + 1, piece[-1])):
            if p not in junction:
                meet[p].append(e)
    used = [False] * len(pieces)

    def follow(e: int, stop: Callable[[_Point], bool]) -> _Ring:
        """The pieces joined from end *e* on, until *stop* holds at the tail."""
        path: _Ring = []
        while True:
            used[e >> 1] = True
            piece = pieces[e >> 1]
            path += piece[len(path) > 0 :] if e % 2 == 0 else piece[-1 - (len(path) > 0) :: -1]
            e ^= 1
            if stop(path[-1]):
                return path
            a, b = meet[path[-1]]
            e = b if a == e else a

    paths = [
        follow(e, junction.__contains__)
        for e in range(2 * len(pieces))
        if not used[e >> 1] and pieces[e >> 1][-(e % 2)] in junction
    ]
    cycles = [follow(2 * i, pieces[i][0].__eq__) for i in range(len(pieces)) if not used[i]]
    return paths, cycles


def _bridges(paths: list[_Ring]) -> set[int]:
    """The *paths* that lie on no cycle, found by Tarjan's lowpoints without recursion.

    Parallel paths each lie on the cycle they make together.
    """
    graph: dict[_Point, list[tuple[_Point, int]]] = defaultdict(list)
    for k, path in enumerate(paths):
        if path[0] != path[-1]:
            graph[path[0]].append((path[-1], k))
            graph[path[-1]].append((path[0], k))
    order: dict[_Point, int] = {}
    low: dict[_Point, int] = {}
    # The tree edge into each vertex and the vertex it comes from; a root is its own parent.
    tree: dict[_Point, tuple[int, _Point]] = {}
    bridges: set[int] = set()
    for root, ends in graph.items():
        if root in order:
            continue
        order[root] = low[root] = len(order)
        tree[root] = (-1, root)
        stack = [(root, iter(ends))]
        while stack:
            u, around = stack[-1]
            for w, k in around:
                if w not in order:
                    order[w] = low[w] = len(order)
                    tree[w] = (k, u)
                    stack.append((w, iter(graph[w])))
                    break
                if k != tree[u][0]:
                    low[u] = min(low[u], order[w])
            else:
                stack.pop()
                k, parent = tree[u]
                low[parent] = min(low[parent], low[u])
                if low[u] > order[parent]:
                    bridges.add(k)
    return bridges


def _turn(o: _Point, a: _Point, b: _Point) -> int:
    """Twice the signed area of *o*, *a*, *b*: positive when *b* lies left of the line *o*-*a*."""
    return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])


def _from_lowest(cycle: _Ring) -> _Ring:
    """Closed *cycle*, which repeats no vertex, from its lowest vertex, counterclockwise there."""
    i = cycle.index(min(cycle))
    ring = [*cycle[i:-1], *cycle[:i], cycle[i]]
    # Every other vertex lies right of the lowest, so the first edge turns least left.
    return ring[::-1] if _turn(ring[0], ring[1], ring[-2]) < 0 else ring


def _angle_key(p: _Point) -> Callable[[_Point], Any]:
    """A sort key that orders points counterclockwise around *p*, from the angle -pi."""
    px, py = p

    def compare(a: _Point, b: _Point) -> int:
        ax, ay, bx, by = a[0] - px, a[1] - py, b[0] - px, b[1] - py
        # Angles in (-pi, 0] come before angles in (0, pi].
        if (low := ay < 0 or (ay == 0 and ax > 0)) != (by < 0 or (by == 0 and bx > 0)):
            return -1 if low else 1
        cross = ax * by - ay * bx
        return (cross < 0) - (cross > 0)

    return cmp_to_key(compare)


class _Walks:
    """Paths between junctions, walked into rings where only the geometry picks each turn.

    A walk starts at the lowest junction with an unused path, on the first of those
    counterclockwise from the angle -pi, and at each junction takes the unused path nearest
    clockwise of the one it arrived on: the sharpest left turn from the direction of travel.
    A walk stuck at its tail goes on from its head.  It splits where it passes a vertex
    twice; an open walk keeps those loops, and the rest is dropped.
    """

    def __init__(self, paths: list[_Ring]) -> None:
        self.paths = paths
        # End 2k leaves path k at its start and 2k + 1 at its end; slots hold them by junction.
        self.at: dict[_Point, list[int]] = defaultdict(list)
        for k, path in enumerate(paths):
            self.at[path[0]].append(2 * k)
            self.at[path[-1]].append(2 * k + 1)
        self.slots: list[int] = []
        self.slot = [0] * (2 * len(paths))
        # Each slot points at the slot clockwise of it, or past it to one not yet used.
        self.before: list[int] = []
        for p, ends in self.at.items():
            key = _angle_key(p)
            ends.sort(key=lambda e: key(paths[e >> 1][1] if e % 2 == 0 else paths[e >> 1][-2]))
            n = len(self.slots)
            self.before += [n + len(ends) - 1, *range(n, n + len(ends) - 1)]
            for e in ends:
                self.slot[e] = len(self.slots)
                self.slots.append(e)
        self.used = [False] * len(self.slots)
        self.free = {p: len(ends) for p, ends in self.at.items()}

    def right_of(self, e: int) -> int:
        """The unused end nearest clockwise of end *e* at its junction."""
        before, used = self.before, self.used
        i = root = before[self.slot[e]]
        while used[root]:
            root = before[root]
        while used[i]:
            before[i], i = root, before[i]
        return self.slots[root]

    def walk(self, e: int, stop: _Point | None) -> _Ring:
        """The points from end *e* on, until the walk reaches *stop* or finds no unused end."""
        pts = [self.paths[e >> 1][-(e % 2)]]
        while True:
            path = self.paths[e >> 1]
            pts += path[1:] if e % 2 == 0 else path[-2::-1]
            for end, p in ((e, pts[-len(path)]), (e ^ 1, pts[-1])):
                self.used[self.slot[end]] = True
                self.free[p] -= 1
            if pts[-1] == stop or not self.free[pts[-1]]:
                return pts
            e = self.right_of(e ^ 1)

    def rings(self, relation_id: int, role: str, *, log: bool = True) -> list[_Ring]:
        rings: list[_Ring] = []
        for start in sorted(self.at):
            i = self.slot[self.at[start][0]]
            while self.free[start]:
                while self.used[i]:
                    i += 1
                chain = self.walk(self.slots[i], start)
                if chain[-1] != start and self.free[start]:
                    chain = [*self.walk(self.right_of(self.slots[i]), None)[:0:-1], *chain]
                loops = _loops(chain)
                rings += loops
                if log and chain[0] != chain[-1]:
                    # Each kept loop takes its points but the one where it leaves the path.
                    rest = len(chain) - sum(len(loop) - 1 for loop in loops)
                    logger.debug(
                        f"relation {relation_id}: dropped an open {role} path of {rest} points"
                    )
        return rings


def _assemble_rings(
    ways: list[_Ring], relation_id: int = 0, role: str = "outer", *, log: bool = True
) -> list[_Ring]:
    """Stitch one role's noded ways (see `_node`) into closed rings.

    The rings depend only on the edges that an odd number of ways hold, not on member
    order, way direction, or where the ways end.  Edges that lie on no cycle, such as a
    spur, are logged and dropped.  A cycle through no junction is a ring, and the other
    paths are walked into rings by `_Walks`.  Each ring runs counterclockwise from its
    lowest vertex, and the rings come sorted.  Dropped material is logged when *log* holds.
    """
    paths, cycles = _paths(ways)
    if bridges := _bridges(paths):
        if log:
            logger.debug(f"relation {relation_id}: dropped {role} paths on no ring: {len(bridges)}")
        paths, more = _paths([path for k, path in enumerate(paths) if k not in bridges])
        cycles += more
    # A cycle repeats no vertex, so one of four points has three distinct ones.
    rings = [cycle for cycle in cycles if len(cycle) > 3] + _Walks(paths).rings(
        relation_id, role, log=log
    )
    return sorted(map(_from_lowest, rings))


def _area2(ring: _Ring) -> int:
    """Twice the shoelace area of a closed ring, positive when it runs counterclockwise."""
    return sum(x0 * y1 - x1 * y0 for (x0, y0), (x1, y1) in pairwise(ring))


# Pairs per box, past which `_touching_boxes` gives up on boxes that overlap heavily.
_BOX_PAIRS = 64


def _touching_boxes(boxes: list[_Box], *, bounded: bool = False) -> list[tuple[int, int]] | None:
    """Pairs of boxes ``(xmin, xmax, ymin, ymax)`` that overlap or touch.

    A sweep in x keeps the open boxes in rows about one box tall, so a box meets only the
    open boxes in its own rows. The sweep runs in y instead when boxes then cross fewer rows.
    When *bounded*, None past ``_BOX_PAIRS`` pairs per box.
    """

    def crossings(lo: int) -> tuple[int, int]:
        sizes = sorted(b[lo + 1] - b[lo] for b in boxes)
        span = max(b[lo + 1] for b in boxes) - min(b[lo] for b in boxes)
        size = max(sizes[len(sizes) // 2], span // len(boxes)) or 1
        return sum(b[lo + 1] // size - b[lo] // size for b in boxes), size

    (crossed, height), (crossed_in_y, width) = crossings(2), crossings(0)
    if crossed_in_y < crossed:
        boxes, height = [(y0, y1, x0, x1) for x0, x1, y0, y1 in boxes], width
    rows: dict[int, list[int]] = defaultdict(list)
    pairs: list[tuple[int, int]] = []
    limit = _BOX_PAIRS * len(boxes) + 4096 if bounded else len(boxes) ** 2
    for i in sorted(range(len(boxes)), key=lambda i: boxes[i][0]):
        x0, _, y0, y1 = boxes[i]
        first = y0 // height
        for row in range(first, y1 // height + 1):
            open_boxes = rows[row] = [j for j in rows[row] if boxes[j][1] >= x0]
            pairs += [
                (i, j)
                for j in open_boxes
                if boxes[j][2] <= y1
                and y0 <= boxes[j][3]
                and max(first, boxes[j][2] // height) == row  # the pair's first shared row
            ]
            open_boxes.append(i)
        if len(pairs) > limit:
            return None
    return pairs


# ---------------------------------------------------------------------------
# Even-odd fill of a relation's rings
# ---------------------------------------------------------------------------


def _on_segment(p: _Point, a: _Point, b: _Point) -> bool:
    """Return ``True`` if *p* lies on segment *a*-*b*."""
    (x, y), (x0, y0), (x1, y1) = p, a, b
    return (
        (x0 <= x <= x1 or x1 <= x <= x0)
        and (y0 <= y <= y1 or y1 <= y <= y0)
        and (x1 - x0) * (y - y0) == (y1 - y0) * (x - x0)
    )


def _in_pixel(p: _Point, a: _Point, b: _Point) -> bool:
    """Return ``True`` if segment *a*-*b* meets the pixel of the grid point *p*.

    The pixel of ``(x, y)`` is ``[x - 1/2, x + 1/2) x [y - 1/2, y + 1/2)``, so the pixels
    tile the plane.
    """
    (x, y), (x0, y0), (x1, y1) = p, a, b
    if not (min(x0, x1) <= x <= max(x0, x1) and min(y0, y1) <= y <= max(y0, y1)):
        return False
    u, v = x1 - x0, y1 - y0
    turn = 2 * (u * (y - y0) - v * (x - x0))
    # Twice the turn from a-b to the lower left, lower right, upper left, upper right corner.
    corners = (turn - u + v, turn - u - v, turn + u + v, turn + u - v)
    low, high = min(corners), max(corners)
    if low > 0 or high < 0:
        return False
    # A line through one corner only grazes the pixel, which holds just its lower left one.
    if corners.count(0) == 1 and 0 in (low, high):
        return corners[0] == 0
    return True


def _crossing(p1: _Point, p2: _Point, q1: _Point, q2: _Point) -> _Point | None:
    """The grid point nearest where segments *p1*-*p2* and *q1*-*q2* properly cross, if they do.

    A coordinate halfway between grid points rounds up, so the crossing lies in the point's
    pixel (see `_in_pixel`).
    """
    (ax, ay), (bx, by), (cx, cy), (dx, dy) = p1, p2, q1, q2
    ux, uy, vx, vy = bx - ax, by - ay, dx - cx, dy - cy
    den = vx * uy - vy * ux
    t = vx * (cy - ay) - vy * (cx - ax)
    s = ux * (cy - ay) - uy * (cx - ax)
    if den < 0:
        den, t, s = -den, -t, -s
    if not (0 < t < den and 0 < s < den):
        return None
    return ax + (2 * t * ux + den) // (2 * den), ay + (2 * t * uy + den) // (2 * den)


def _ring_box(ring: _Ring) -> _Box:
    xs, ys = [p[0] for p in ring], [p[1] for p in ring]
    return min(xs), max(xs), min(ys), max(ys)


class _Spans:
    """A centered interval tree over spans ``(lo, hi, item)``, for the items whose span holds x."""

    def __init__(self, spans: list[tuple[int, int, int]]) -> None:
        ends = sorted(x for lo, hi, _ in spans for x in (lo, hi))
        self.center = ends[len(ends) // 2] if ends else 0
        mid = [s for s in spans if s[0] <= self.center <= s[1]]
        self.by_lo = sorted(mid)
        self.by_hi = sorted(mid, key=lambda s: s[1], reverse=True)
        left = [s for s in spans if s[1] < self.center]
        right = [s for s in spans if s[0] > self.center]
        self.left = _Spans(left) if left else None
        self.right = _Spans(right) if right else None

    def holding(self, x: float) -> Iterator[int]:
        node: _Spans | None = self
        while node is not None:
            if x < node.center:
                yield from (s[2] for s in takewhile(lambda s: s[0] <= x, node.by_lo))
                node = node.left
            elif x > node.center:
                yield from (s[2] for s in takewhile(lambda s: s[1] >= x, node.by_hi))
                node = node.right
            else:
                yield from (s[2] for s in node.by_lo)
                node = None


class _Chains:
    """A ring cut into chains monotone in both x and y, so a chain's ends bound its box.

    Each chain lists its vertices by ascending x, with the ring index of its first vertex
    and the step, 1 or -1, to the next one's.  A monotone chain cannot cross itself.
    """

    def _add(self, ring: _Ring, start: int, end: int, kind: tuple[bool, bool]) -> None:
        self.kinds.append(kind)
        if kind[0]:
            self.chains.append((ring[start : end + 1], start, 1))
        else:
            self.chains.append((ring[start : end + 1][::-1], end, -1))

    def __init__(self, ring: _Ring) -> None:
        self.chains: list[tuple[_Ring, int, int]] = []
        # Whether x and y rise along each chain in ring order.
        self.kinds: list[tuple[bool, bool]] = []
        (x0, y0), (x1, y1) = ring[0], ring[1]
        kind, start = (x1 > x0, y1 > y0), 0
        for k in range(1, len(ring) - 1):
            (x0, y0), (x1, y1) = ring[k], ring[k + 1]
            if (x1 > x0, y1 > y0) != kind:
                self._add(ring, start, k, kind)
                kind, start = (x1 > x0, y1 > y0), k
        self._add(ring, start, len(ring) - 1, kind)
        self.closed = ring[0] == ring[-1]
        self.spans: _Spans | None = None
        # Every chain's x range, upright ones included, built on the first `holds`.
        self.columns: _Spans | None = None
        self.scans = 0

    def apart(self, c: int, d: int) -> bool:
        """Whether chains *c* and *d* follow one another and meet only where they join.

        Along two chains in which x rises, the one before the joint lies left of it and the
        one after it right of it; likewise for y.
        """
        n, gap = len(self.kinds), abs(c - d)
        if n < 3 or not (gap == 1 or (gap == n - 1 and self.closed)):
            return False
        (cx, cy), (dx, dy) = self.kinds[c], self.kinds[d]
        return (cx and dx) or (cy and dy)

    def holds(self, point: _Point) -> bool:
        """Whether *point* lies on the ring."""
        x, y = point
        if self.columns is None:
            self.columns = _Spans([(c[0][0][0], c[0][-1][0], i) for i, c in enumerate(self.chains)])
        for i in self.columns.holding(x):
            pts = self.chains[i][0]
            if min(pts[0][1], pts[-1][1]) <= y <= max(pts[0][1], pts[-1][1]):
                edges = pairwise(
                    islice(pts, max(bisect_left(pts, x, key=lambda p: p[0]) - 1, 0), None)
                )
                if any(
                    _on_segment(point, a, b) for a, b in takewhile(lambda e: e[0][0] <= x, edges)
                ):
                    return True
        return False

    def contains(self, point: _Point, scale: int = 1) -> bool:
        """Ray-casting test for the point *point* / *scale*, off the ring."""
        x, y = point
        self.scans += 1
        if self.spans is None and self.scans > 8:  # the tree pays off over many points
            spans = [(c[0][0][0], c[0][-1][0], i) for i, c in enumerate(self.chains)]
            self.spans = _Spans([s for s in spans if s[0] < s[1]])  # vertical ones never count
        inside = False
        for i in range(len(self.chains)) if self.spans is None else self.spans.holding(x / scale):
            pts = self.chains[i][0]
            if pts[0][0] * scale <= x < pts[-1][0] * scale:
                k = bisect_right(pts, x, key=lambda p: p[0] * scale) - 1
                (x0, y0), (x1, y1) = pts[k], pts[k + 1]
                if (y - y0 * scale) * (x1 - x0) < (y1 - y0) * (x - x0 * scale):
                    inside = not inside
        return inside


_Edge = tuple[int, int]  # a ring and the index of the edge's first vertex in it
_Segment = tuple[_Point, _Point, int, int]  # an edge not upright: left end, right end, ring, index


def _above(e: _Segment, t: _Segment) -> bool:
    """Whether segment *e* lies above *t*, where both span the x of the later left end.

    Segments through one point there compare by direction, and overlapping ones by index.
    """
    if e is t:
        return False
    (a, b, *ie), (c, d, *it) = e, t
    if a[0] >= c[0]:
        if turn := _turn(c, d, a):
            return turn > 0
    elif turn := _turn(a, b, c):
        return turn < 0
    if turn := (d[0] - c[0]) * (b[1] - a[1]) - (d[1] - c[1]) * (b[0] - a[0]):
        return turn > 0
    return ie > it


def _reaches(e: _Segment, t: _Segment) -> bool:
    """Whether segment *e* is *t* or lies above it (see `_above`)."""
    return e is t or _above(e, t)


def _crosses(e: _Segment, t: _Segment) -> bool:
    return _crossing(e[0], e[1], t[0], t[1]) is not None


# A block of `_Blocks` splits past twice this many items and merges under half of it.
_LOAD = 256


class _Blocks[T]:
    """A list in an order its caller keeps, stored in blocks of at most ``2 * _LOAD`` items.

    A position, a block and an index in it, comes from bisecting the blocks by their last
    items and then one block.  An insert or delete shifts the rest of one block, and a
    split or merge the list of blocks, so each costs O(log n + _LOAD + n / _LOAD) (the
    blocked list of G. Jenks's sortedcontainers).
    """

    def __init__(self) -> None:
        self.blocks: list[list[T]] = []

    def find(self, after: Callable[[T], bool]) -> tuple[int, int]:
        """The position of the first item for which *after* holds, as it does for all past it."""
        blocks = self.blocks
        b = bisect_left(blocks, True, key=lambda block: after(block[-1]))
        if b == len(blocks):
            return (b - 1, len(blocks[-1])) if blocks else (0, 0)
        return b, bisect_left(blocks[b], True, key=after)

    def walk(self, pos: tuple[int, int]) -> Iterator[T]:
        """The items from *pos* on."""
        blocks, (b, i) = self.blocks, pos
        while b < len(blocks):
            block = blocks[b]
            while i < len(block):
                yield block[i]
                i += 1
            b, i = b + 1, 0

    def before(self, pos: tuple[int, int]) -> T | None:
        """The item right before *pos*."""
        b, i = pos
        if i:
            return self.blocks[b][i - 1]
        return self.blocks[b - 1][-1] if b else None

    def insert(self, pos: tuple[int, int], item: T) -> tuple[T | None, T | None]:
        """Insert *item* at *pos*, and return the items now right below and above it."""
        below, above = self.before(pos), next(self.walk(pos), None)
        blocks, (b, i) = self.blocks, pos
        if not blocks:
            blocks.append([])
        block = blocks[b]
        block.insert(i, item)
        if len(block) > 2 * _LOAD:
            blocks[b : b + 1] = [block[:_LOAD], block[_LOAD:]]
        return below, above

    def pop(self, pos: tuple[int, int]) -> tuple[T | None, T | None]:
        """Remove the item at *pos*, and return the items that were right below and above it."""
        rest = self.walk(pos)
        next(rest)
        below, above = self.before(pos), next(rest, None)
        blocks, (b, i) = self.blocks, pos
        block = blocks[b]
        del block[i]
        if len(block) < _LOAD // 2 and len(blocks) > 1:
            c = min(b, len(blocks) - 2)
            merged = blocks[c] + blocks[c + 1]
            half = len(merged) // 2
            parts = [merged] if len(merged) <= 2 * _LOAD else [merged[:half], merged[half:]]
            blocks[c : c + 2] = parts
        elif not block:
            del blocks[b]
        return below, above


class _Sweep:
    """Segments that do not cross, from bottom to top along a vertical line swept in x.

    The line at x holds the segments whose x span ``[left, right)`` holds x.  Their order
    does not change while they are on it, so the line keeps them in a `_Blocks`.
    """

    def __init__(self) -> None:
        self.starts: dict[int, list[_Segment]] = defaultdict(list)
        self.ends: dict[int, list[_Segment]] = defaultdict(list)
        self.line: _Blocks[_Segment] = _Blocks()

    def add(self, p: _Point, q: _Point, ring: int, index: int) -> None:
        a, b = (p, q) if p < q else (q, p)
        self.starts[a[0]].append(segment := (a, b, ring, index))
        self.ends[b[0]].append(segment)

    def advance(self, x: int) -> bool:
        """Move the line to *x*, past every x with segment ends; False on a crossing.

        Segments become neighbors only here, and a crossing pair is neighbors just before
        the leftmost crossing, so testing each new pair of neighbors finds it.
        """
        line = self.line
        for s in self.ends.pop(x, []):
            pos = line.find(partial(_reaches, t=s))
            if next(line.walk(pos), None) is not s:
                return False  # only crossings leave the line out of order
            below, above = line.pop(pos)
            if below is not None and above is not None and _crosses(below, above):
                return False
        for s in self.starts.pop(x, []):
            below, above = line.insert(line.find(partial(_above, t=s)), s)
            if (below is not None and _crosses(below, s)) or (
                above is not None and _crosses(s, above)
            ):
                return False
        return True

    def around(self, p: _Point) -> tuple[_Segment | None, Iterator[_Segment]]:
        """The segment on the line right below *p*, and those through *p* from bottom to top."""
        line = self.line
        pos = line.find(lambda e: _turn(e[0], e[1], p) <= 0)
        return line.before(pos), takewhile(lambda e: not _turn(e[0], e[1], p), line.walk(pos))

    def between(self, p: _Point, q: _Point) -> Iterator[_Segment]:
        """The segments on the line that pass strictly between *p* and *q*, right above it."""
        pos = self.line.find(lambda e: _turn(e[0], e[1], p) < 0)
        return takewhile(lambda e: _turn(e[0], e[1], q) > 0, self.line.walk(pos))


_RingEdge = tuple[int, int, _Point, _Point]
_Crossing = tuple[_Edge, _Edge, _Point, bool]


class _Contacts:
    """Where the *members* rings meet: vertices on edges, crossings, and touching rings.

    A ring may also be an open way.  An edge takes the vertices that lie on it.  Given the
    rings' *crossings*, the rings are snap rounded: each vertex and rounded crossing is the
    center of a hot pixel, and an edge passes through the center of every hot pixel it
    meets.  Edges then meet only at their ends or overlap whole (J. D. Hobby, 1999,
    Practical segment intersection with finite precision output).
    """

    def __init__(self, outers: int, crossings: list[_Crossing] | None = None) -> None:
        self.outers = outers
        self.snap = crossings is not None
        self.takes = _in_pixel if self.snap else _on_segment
        # Points to insert in an edge, each with a source ring.  The rings are all kept when
        # snap rounding, so each edge then holds each hot pixel once, with its own ring.
        self.splits: dict[_Edge, set[tuple[_Point, int]]] = defaultdict(set)
        # Ring pairs (a <= b) that touch or cross; (a, a) when a ring touches itself.
        self.links: set[tuple[int, int]] = set()
        # The rings through each vertex that two rings share.
        self.meets: dict[_Point, set[int]] = defaultdict(set)
        # The vertices of each ring that lie on an outer ring other than itself.
        self.on: dict[int, set[_Point]] = defaultdict(set)
        # The edges that properly cross, their rounded crossing, and whether it is exact.
        self.crossings: list[_Crossing] = []
        # The rounded crossings on each edge.
        self.hot: dict[_Edge, set[_Point]] = defaultdict(set)
        for e, f, point, _ in crossings or []:
            self.hot[e].add(point)
            self.hot[f].add(point)
            self.splits[e].add((point, e[0]))
            self.splits[f].add((point, f[0]))
            self.links.add((min(e[0], f[0]), max(e[0], f[0])))

    def _insert(self, first: _RingEdge, second: _RingEdge) -> bool:
        """Mark the points of *second* that the edge *first* takes for insertion in it."""
        (a, ea, p1, p2), (b, eb, q1, q2) = first, second
        found = False
        for q in (q1, q2, *self.hot[b, eb]) if self.snap else (q1, q2):
            if q not in (p1, p2) and self.takes(q, p1, p2):
                self.splits[a, ea].add((q, a if self.snap else b))
                if a < self.outers:
                    self.on[b].add(q)
                found = True
        return found

    def _meet(self, first: _RingEdge, second: _RingEdge) -> None:
        (a, ea, p1, p2), (b, eb, q1, q2) = first, second
        link = self._insert(first, second) | self._insert(second, first)
        shared = [p for p in (p1, p2) if p in (q1, q2)]
        if shared and a != b:
            if a < self.outers:
                self.on[b].update(shared)
            if b < self.outers:
                self.on[a].update(shared)
            for p in shared:
                self.meets[p].update((a, b))
            link = True
        elif not (shared or link or self.snap) and (point := _crossing(p1, p2, q1, q2)):
            # A crossing on the grid lies on both edges; one off it needs snap rounding.
            exact = _on_segment(point, p1, p2) and _on_segment(point, q1, q2)
            self.crossings.append(((a, ea), (b, eb), point, exact))
            # A crossing within a role is a meeting, whether or not a member put a vertex there.
            if (a < self.outers) == (b < self.outers):
                self.meets[point].update((a, b))
            link = True
        if link:
            self.links.add((min(a, b), max(a, b)))

    def _walk(self, first: tuple[int, int], second: tuple[int, int], chains: list[_Chains]) -> None:
        """Meet every edge of one chain with each edge of the other whose box touches it."""
        (a, ca), (b, cb) = first, second
        (pa, fa, sa), (pb, fb, sb) = chains[a].chains[ca], chains[b].chains[cb]
        # Whether y falls along each chain, so its ends bound a stretch of it.
        fall_a, fall_b = pa[-1][1] < pa[0][1], pb[-1][1] < pb[0][1]
        stack = [(0, len(pa) - 1, 0, len(pb) - 1)]
        while stack:
            i, j, k, m = stack.pop()
            (ax0, ay0), (ax1, ay1), (bx0, by0), (bx1, by1) = pa[i], pa[j], pb[k], pb[m]
            if fall_a:
                ay0, ay1 = ay1, ay0
            if fall_b:
                by0, by1 = by1, by0
            if ax1 < bx0 or bx1 < ax0 or ay1 < by0 or by1 < ay0:
                continue
            if j - i > 1 and j - i >= m - k:
                mid = (i + j) // 2
                stack += [(i, mid, k, m), (mid, j, k, m)]
            elif m - k > 1:
                mid = (k + m) // 2
                stack += [(i, j, k, mid), (i, j, mid, m)]
            else:
                ea = fa + i if sa == 1 else fa - i - 1
                eb = fb + k if sb == 1 else fb - k - 1
                self._meet((a, ea, pa[i], pa[j]), (b, eb, pb[k], pb[m]))

    def boxed(
        self, chains: list[_Chains], members: Iterable[int], *, bounded: bool = False
    ) -> bool:
        """Meet the edges of chains whose boxes touch; False when *bounded* and they overlap."""
        boxes: list[_Box] = []
        owners: list[tuple[int, int]] = []
        for r in members:
            for c, (pts, _, _) in enumerate(chains[r].chains):
                ya, yb = pts[0][1], pts[-1][1]
                boxes.append((pts[0][0], pts[-1][0], min(ya, yb), max(ya, yb)))
                owners.append((r, c))
        pairs = _touching_boxes(boxes, bounded=bounded) if len(boxes) > 1 else []
        for u, v in pairs or []:
            (a, c), (b, d) = owners[u], owners[v]
            # Snapping can bend a chain through a pixel by the joint, so the pair still meets.
            if a != b or self.snap or not chains[a].apart(c, d):
                self._walk(owners[u], owners[v], chains)
        return pairs is not None

    def _touch(self, edge: _Edge, point: _Point, rings: list[int]) -> None:
        """Mark *point*, a vertex of *rings*, for insertion in *edge*, which it lies inside."""
        r = edge[0]
        for b in rings:
            self.splits[edge].add((point, b))
            self.links.add((min(r, b), max(r, b)))
            if r < self.outers and r != b:
                self.on[b].add(point)

    def _share(self, point: _Point, rings: list[int]) -> None:
        """Record *point* as a vertex that the *rings* share."""
        self.meets[point].update(rings)
        outers = [r for r in rings if r < self.outers]
        for r in rings:
            if outers and outers != [r]:
                self.on[r].add(point)

    def _column(
        self,
        sweep: _Sweep,
        points: list[_Point],
        walls: list[tuple[int, int, int, int]],
        at: dict[_Point, list[int]],
    ) -> bool:
        """Move *sweep* to the *points* and upright *walls* of one x, and find what they touch."""
        x = points[0][0]
        if not sweep.advance(x):
            return False
        for y0, y1, _, _ in walls:
            if any(a[0] < x for a, *_ in sweep.between((x, y0), (x, y1))):
                return False  # an edge crosses the wall
        active: list[tuple[int, int, int]] = []
        w = 0
        for p in points:
            for a, _, r, k in sweep.around(p)[1]:
                if a != p:
                    self._touch((r, k), p, at[p])
            while w < len(walls) and walls[w][0] < p[1]:
                heappush(active, (walls[w][1], *walls[w][2:]))
                w += 1
            while active and active[0][0] <= p[1]:
                heappop(active)
            for _, r, k in active:
                self._touch((r, k), p, at[p])
        return True

    def shared(self, rings: list[_Ring], members: Iterable[int]) -> dict[_Point, list[int]]:
        """Record the vertices that rings share, and return the rings through each vertex."""
        at: dict[_Point, list[int]] = defaultdict(list)
        for r in members:
            ring = rings[r]
            for p in ring[:-1] if ring[0] == ring[-1] else ring:
                at[p].append(r)
        for p, rs in at.items():
            if len(rs) > 1:
                self._share(p, rs)
        return at

    def swept(self, rings: list[_Ring], members: Iterable[int]) -> bool:
        """Find the contacts by a sweep from left to right; False when two edges cross.

        The sweep keeps the edges that cross the sweep line from bottom to top and tests
        only neighbors for a crossing (M. I. Shamos and D. Hoey, 1976, Geometric
        intersection problems).  With none, the edges through a vertex are neighbors too.
        """
        members = list(members)
        at = self.shared(rings, members)
        walls: dict[int, list[tuple[int, int, int, int]]] = defaultdict(list)
        sweep = _Sweep()
        for r in members:
            for k, (p, q) in enumerate(pairwise(rings[r])):
                if p[0] == q[0]:
                    walls[p[0]].append((min(p[1], q[1]), max(p[1], q[1]), r, k))
                else:
                    sweep.add(p, q, r, k)
        columns: dict[int, list[_Point]] = defaultdict(list)
        for p in at:
            columns[p[0]].append(p)
        return all(
            self._column(sweep, sorted(columns[x]), sorted(walls.get(x, [])), at)
            for x in sorted(columns)
        )


# A face's state: 0 when an odd number of rings surround it, and k + 1 for each block k of
# outer rings (see `_blocks`) an odd number of whose rings do.  A set stays as small as the
# nesting, however many outer rings there are.
_State = frozenset[int]


def _roots(n: int, pairs: Iterable[Sequence[int]]) -> list[int]:
    """The component of each of *n* items, named by one of them, once *pairs* join them."""
    parent = list(range(n))

    def root(i: int) -> int:
        while parent[i] != i:
            parent[i] = i = parent[parent[i]]
        return i

    for a, *rest in pairs:
        for b in rest:
            parent[root(a)] = root(b)
    return [root(i) for i in range(n)]


def _cycles_from(
    graph: list[list[int]], start: int, order: list[int], low: list[int]
) -> list[list[int]]:
    """The biconnected components with a cycle that a depth-first search from *start* finds."""
    order[start] = low[start] = count = 0
    path, stack = [start], [(start, iter(graph[start]))]
    found: list[list[int]] = []
    while stack:
        u, around = stack[-1]
        for w in around:
            if order[w] < 0:
                count += 1
                order[w] = low[w] = count
                path.append(w)
                stack.append((w, iter(graph[w])))
                break
            low[u] = min(low[u], order[w])
        else:
            stack.pop()
            if not stack:
                break
            parent = stack[-1][0]
            low[parent] = min(low[parent], low[u])
            if low[u] >= order[parent]:
                # The component hangs from the parent; one edge alone holds no cycle.
                component = [parent]
                while component[-1] != u:
                    component.append(path.pop())
                if len(component) > 2:
                    found.append(component)
    return found


def _blocks(n: int, shared: list[list[int]]) -> list[int]:
    """The block of each of *n* rings, given the rings through each vertex that some share.

    Rings lie in one block when a cycle of their edges runs through both, so rings that
    touch at one vertex stay apart.  No stitching of their ways changes the blocks.  Two
    rings share a block when one biconnected component of the graph of rings and shared
    vertices holds both, found by Tarjan's lowpoints.
    """
    graph: list[list[int]] = [[] for _ in range(n)]
    graph += [list(rs) for rs in shared]
    for k, rs in enumerate(shared, n):
        for r in rs:
            graph[r].append(k)
    order, low = [-1] * len(graph), [0] * len(graph)
    joined: list[list[int]] = []
    for start in range(n):
        if order[start] < 0:
            joined += [[v for v in c if v < n] for c in _cycles_from(graph, start, order, low)]
    return _roots(n, joined)


def _filled(state: _State) -> bool:
    """A face is filled inside an odd number of rings, one of them an outer ring."""
    return 0 in state and len(state) > 1


def _by_angle(p: _Point, ends: list[_Point]) -> None:
    """Sort *ends* counterclockwise around *p*, from the angle -pi."""
    ends.sort(key=_angle_key(p))


class _Graph:
    """Edges with each vertex's neighbors in cyclic angle order, and the cycles around faces.

    A directed edge's face lies on its left, so the next edge of a face is the sharpest
    left turn: the edge nearest clockwise of the reversed one.
    """

    def __init__(self, edges: list[tuple[_Point, _Point]]) -> None:
        self.around: dict[_Point, list[_Point]] = defaultdict(list)
        for p, q in edges:
            self.around[p].append(q)
            self.around[q].append(p)
        self.slot: dict[tuple[_Point, _Point], int] = {}
        for p, ends in self.around.items():
            if len(ends) > 2:  # two ends are in cyclic order either way
                _by_angle(p, ends)
            for i, q in enumerate(ends):
                self.slot[p, q] = i
        self.face: dict[tuple[_Point, _Point], int] = {}
        self.cycles: list[list[tuple[_Point, _Point]]] = []
        for first in self.slot:
            edge, cycle = first, []
            while edge not in self.face:
                self.face[edge] = len(self.cycles)
                cycle.append(edge)
                p, q = edge
                edge = (q, self.around[q][self.slot[q, p] - 1])
            if cycle:
                self.cycles.append(cycle)

    def rings(self, bounding: set[tuple[_Point, _Point]]) -> list[_Ring]:
        """Simple rings of the *bounding* edges, each turning sharpest left where they meet."""
        rings: list[_Ring] = []
        seen: set[tuple[_Point, _Point]] = set()
        for first in self.slot:
            if first not in bounding or first in seen:
                continue
            edge, ring = first, []
            while edge not in seen:
                seen.add(edge)
                p, q = edge
                ring.append(p)
                ends, i = self.around[q], self.slot[q, p] - 1
                while (q, ends[i % len(ends)]) not in bounding:
                    i -= 1
                edge = (q, ends[i % len(ends)])
            rings += _split_at_repeats([*ring, ring[0]])
        return rings


def _faces(paths: list[tuple[list[_Point], _State]], outside: _State) -> list[_Ring]:
    """Rings around the filled faces of closed, noded *paths*, the filled side on the left.

    Crossing a path flips a face's state by the path's set, and *outside* is the state of
    the face left of the lowest vertex.  Rings that meet at a vertex come back apart.
    """
    flips: dict[tuple[_Point, _Point], _State] = defaultdict(frozenset)
    for pts, change in paths:
        for p, q in pairwise(pts):
            if p != q:
                edge = (p, q) if p < q else (q, p)
                flips[edge] = flips[edge] ^ change
    graph = _Graph(list(flips))
    # Every neighbor of the lowest vertex lies right of it, so the last turns furthest left.
    low = min(graph.around)
    _by_angle(low, ends := list(graph.around[low]))
    state = {graph.face[low, ends[-1]]: outside}
    queue = list(state)
    for c in queue:
        for p, q in graph.cycles[c]:
            if (other := graph.face[q, p]) not in state:
                state[other] = state[c] ^ flips[(p, q) if p < q else (q, p)]
                queue.append(other)
    face = graph.face
    return graph.rings(
        {e for e in face if _filled(state[face[e]]) and not _filled(state[face[e[1], e[0]]])}
    )


def _noded(ring: _Ring, r: int, contacts: _Contacts, kept: list[bool]) -> list[_Point]:
    """*ring* with the points of kept rings on its edges, in order along each edge."""
    pts = [ring[0]]
    for k, (a, b) in enumerate(pairwise(ring)):
        if extra := contacts.splits.get((r, k)):
            (ax, ay), ux, uy = a, b[0] - a[0], b[1] - a[1]
            on = {p for p, source in extra if kept[source]} - {a, b}
            # Along the edge, the points' pixels and so their projections come in order.
            pts += sorted(on, key=lambda p: (p[0] - ax) * ux + (p[1] - ay) * uy)
        pts.append(b)
    return pts


def _distinct(ways: list[_Ring], outers: int) -> tuple[list[_Ring], int, list[list[_Edge]]]:
    """Each role's edges of *ways* once, as chains, the outer chains first.

    Also returns the number of outer chains and, for each way, the chain edge of each of
    its edges, so parallel copies of an edge share one.
    """
    first: dict[tuple[bool, _Point, _Point], _Edge] = {}
    chains: list[_Ring] = []
    edges: list[list[_Edge]] = []
    n = 0
    for w, way in enumerate(ways):
        role, chain, mine = w < outers, [way[0]], []
        for p, q in pairwise(way):
            key = (role, p, q) if p < q else (role, q, p)
            if key not in first:
                first[key] = (len(chains), len(chain) - 1)
                chain.append(q)
            elif len(chain) > 1:
                chains.append(chain)
                chain = [q]
            else:
                chain = [q]
            mine.append(first[key])
        chains += [chain] if len(chain) > 1 else []
        edges.append(mine)
        n = len(chains) if role else n
    return chains, n, edges


def _node(ways: list[_Ring], outers: int) -> tuple[list[_Ring], bool]:
    """Split each of *ways* at the vertices of its role's ways that lie inside its edges.

    The first *outers* ways are outer and the rest inner.  Edges that cross stay whole for
    the fill to handle.  Also returns whether no edges cross and no vertex lies inside an
    edge of the other role, so the rings stitched from the noded ways meet only at shared
    vertices.  Contacts are found on each role's distinct edges (see `_distinct`), so
    parallel copies of an edge do not multiply them.
    """
    rings, n, edges = _distinct(ways, outers)
    chains = [_Chains(ring) for ring in rings]
    everyone = range(len(rings))
    contacts = _Contacts(n)
    if not contacts.boxed(chains, everyone, bounded=True):
        contacts = _Contacts(n)
        if not contacts.swept(rings, everyone):
            contacts = _Contacts(n)
            contacts.boxed(chains, everyone)
    outer = [r < n for r in everyone]
    inner = [not o for o in outer]
    apart = not contacts.crossings
    for (r, _), points in contacts.splits.items():
        apart = apart and all(outer[r] == outer[source] for _, source in points)
    # Each way's edges take the points of their distinct edge; the sets are shared.
    splits = contacts.splits
    contacts.splits = defaultdict(set)
    for w, mine in enumerate(edges):
        for k, e in enumerate(mine):
            if e in splits:
                contacts.splits[w, k] = splits[e]
    noded = list(ways)
    for w, _ in contacts.splits:
        if noded[w] is ways[w]:
            noded[w] = _noded(ways[w], w, contacts, outer if w < outers else inner)
    return noded, apart


def _over(edge: _Segment, rings: list[_Ring], shells: int, around: list[int | None]) -> int | None:
    """The smallest shell around the face right above *edge* (see `_enclosing`)."""
    a, _, r, k = edge
    return r if r < shells and rings[r][k] == a else around[r]


def _enclosing(rings: list[_Ring], shells: int) -> list[int | None] | None:
    """The smallest of the first *shells* rings around each ring; None when two edges cross.

    Vertical edges are not swept, so a crossing with one goes unseen; callers pass noded
    rings, which never cross.

    The shells run counterclockwise and the rest, the holes, clockwise, and the rings meet
    only at shared vertices.  At a ring's lowest vertex, the face right below its lowest
    edge there is the face right above the edge before it on the sweep line.  That face
    lies in the edge's ring when the ring is a shell whose inside is above the edge, and
    else in the smallest shell around that ring, which the sweep has already found.
    """
    sweep = _Sweep()
    for r, ring in enumerate(rings):
        for k, (p, q) in enumerate(pairwise(ring)):
            if p[0] != q[0]:
                sweep.add(p, q, r, k)
    lows = [min(ring) for ring in rings]
    firsts: dict[int, set[_Point]] = defaultdict(set)
    for p in lows:
        firsts[p[0]].add(p)
    around: list[int | None] = [None] * len(rings)
    found = [False] * len(rings)
    for x in sorted({p[0] for ring in rings for p in ring}):
        if not sweep.advance(x):
            return None
        for v in sorted(firsts.get(x, ())):
            prev, through = sweep.around(v)
            for edge in through:
                if lows[r := edge[2]] == v and not found[r]:
                    found[r] = True
                    around[r] = None if prev is None else _over(prev, rings, shells, around)
                prev = edge
    return around


def _with_holes(
    shells: list[tuple[_Ring, _Chains | None]], holes: list[_Ring], relation_id: int
) -> list[list[_Ring]]:
    """Give each hole to the smallest shell around it."""
    polygons = [[shell] for shell, _ in shells]
    if len(shells) == 1:
        polygons[0] += holes
        return polygons
    # Twice the midpoint of each hole's first edge, which lies off every shell.
    points = [(h[0][0] + h[1][0], h[0][1] + h[1][1]) for h in holes]
    boxes = [
        (2 * x0, 2 * x1, 2 * y0, 2 * y1) for x0, x1, y0, y1 in (_ring_box(s) for s, _ in shells)
    ]
    boxes += [(x, x, y, y) for x, y in points]
    owner: list[int | None] = [None] * len(holes)
    areas: dict[int, int] = {}
    chains: dict[int, _Chains] = {}
    pairs = _touching_boxes(boxes, bounded=True) if holes else []
    if pairs is None:
        # Boxes that overlap heavily would take a quadratic number of containment tests.
        rings = [shell for shell, _ in shells]
        if (around := _enclosing([*rings, *holes], len(rings))) is not None:
            owner, pairs = around[len(rings) :], []
    for i, j in (_touching_boxes(boxes) if pairs is None else pairs) or []:
        s, h = min(i, j), max(i, j) - len(shells)
        if s >= len(shells) or h < 0:
            continue
        if s not in chains:
            shell, index = shells[s]
            chains[s] = index or _Chains(shell)
            areas[s] = abs(_area2(shell))
        if chains[s].contains(points[h], 2) and ((o := owner[h]) is None or areas[s] < areas[o]):
            owner[h] = s
    for hole, s in zip(holes, owner, strict=True):
        if s is None:
            logger.debug(f"relation {relation_id}: a hole of the even-odd fill has no shell")
        else:
            polygons[s].append(hole)
    return polygons


class _EvenOdd:
    """The even-odd fill of a relation's outer rings and the inner rings they hold.

    The outer rings cover the points inside an odd number of the rings of one block of
    outer rings.  The inner rings of a block are held together when each of their corners
    lies on an outer ring or in the outer cover, and dropped together otherwise.  The fill
    is clipped to the outer cover.  Neither choice depends on how the ways stitch, since
    every ring of every stitching lies in one block (see `_blocks`).
    """

    def _covered(self, point: _Point, outers: list[int]) -> bool:
        """Whether *point*, off the outer rings, lies in the cover of the *outers*."""
        state: _State = frozenset()
        for o in outers:
            x0, x1, y0, y1 = self.boxes[o]
            inside = x0 <= point[0] <= x1 and y0 <= point[1] <= y1
            if inside and self.chains[o].contains(point):
                if self.alone[o]:
                    return True
                state ^= self.flip[o]
        return any(state)

    def _find_contacts(self, *, apart: bool) -> list[list[int]]:
        """Find the contacts of the rings, and return the rings whose boxes touch each ring.

        When the boxes overlap so heavily that comparing them takes quadratic work, a sweep
        finds the contacts and no boxes are compared.  Edges that cross stop the sweep, and
        then the boxes are compared all the same.  Rings *apart* but for shared vertices
        need only those.
        """
        everyone, n = range(len(self.rings)), self.outers
        pairs = _touching_boxes(self.boxes, bounded=True) if len(self.rings) > 1 else []
        self.contacts = _Contacts(n)
        if apart:
            self.contacts.shared(self.rings, everyone)
            self.swept = pairs is None
        elif pairs is None or not self.contacts.boxed(self.chains, everyone, bounded=True):
            self.contacts = _Contacts(n)
            self.swept = self.contacts.swept(self.rings, everyone)
            if self.swept:
                return [[] for _ in self.rings]
            self.contacts = _Contacts(n)
            self.contacts.boxed(self.chains, everyone)
            pairs = _touching_boxes(self.boxes) if len(self.rings) > 1 else []
        partners: list[list[int]] = [[] for _ in self.rings]
        for i, j in pairs or []:
            partners[i].append(j)
            partners[j].append(i)
        return partners

    def _locate(self, members: list[int], points: list[_Point]) -> dict[_Point, _State]:
        """The state at each of *points* from the *members* rings that surround it.

        Each point lies off those rings, or is the lowest vertex of a group of them that
        meet, where it takes the state outside the group.  A sweep keeps the state right
        above each edge on its line, which is the state above the edge right below it,
        flipped by the edge's ring.  That state holds along the edge until a vertex lies on
        it, so the sweep sets it again for the edges through each vertex, from bottom to
        top.  A point takes the state above the edge right below it.
        """
        rings, flip = self.rings, self.flip
        sweep = _Sweep()
        vertices: dict[int, set[_Point]] = defaultdict(set)
        for r in members:
            for k, (p, q) in enumerate(pairwise(rings[r])):
                vertices[p[0]].add(p)
                if p[0] != q[0]:
                    sweep.add(p, q, r, k)
        queries: dict[int, list[_Point]] = defaultdict(list)
        for p in points:
            queries[p[0]].append(p)
        outside: _State = frozenset()
        above: dict[_Edge, _State] = {}
        states: dict[_Point, _State] = {}
        for x in sorted(vertices.keys() | queries.keys()):
            for *_, r, k in sweep.ends.get(x, ()):
                del above[r, k]  # keeps one state per edge on the line
            sweep.advance(x)
            for v in sorted(vertices.get(x, ())):
                below, through = sweep.around(v)
                state = outside if below is None else above[below[2], below[3]]
                for _, _, r, k in through:
                    above[r, k] = state = state ^ flip[r]
            for p in queries.get(x, []):
                below = sweep.around(p)[0]
                states[p] = outside if below is None else above[below[2], below[3]]
        return states

    def _held(self, roots: list[int]) -> list[bool]:
        """Whether each inner ring's block lies in the outer cover, by its corners.

        A corner is a vertex where the ring turns or meets another ring, or a point where
        it crosses an inner ring, itself included.  A vertex inside a straight stretch is left out, so one that noding
        put there for edges that cancel holds nothing back.
        """
        n, on, meets = self.outers, self.contacts.on, self.contacts.meets
        # Only the vertices of an inner ring that touches an outer ring can lie apart.
        touching = {b for a, b in self.contacts.links if a < n <= b}
        touching.update(r for rs in meets.values() if min(rs) < n for r in rs)
        crossed: dict[int, set[_Point]] = defaultdict(set)
        for e, f, point, _ in self.contacts.crossings:
            # No vertex lies at a crossing, so the contact search cannot place it on an outer ring.
            outers = (o for o in self.partners[e[0]] if o < n)
            if e[0] >= n <= f[0] and not any(self.chains[o].holds(point) for o in outers):
                crossed[e[0]].add(point)
                crossed[f[0]].add(point)
        tested = {
            i: [
                p
                for a, p, b in zip([ring[-2], *ring[:-2]], ring[:-1], ring[1:], strict=True)
                if p not in on[i] and (p in meets or not _on_segment(p, a, b))
            ]
            + [p for p in crossed[i] if p not in on[i]]
            if i in touching
            else ring[:1]
            for i, ring in enumerate(self.rings[n:], n)
        }
        held: dict[int, bool] = {}
        if self.swept:
            states = self._locate(list(range(n)), [p for ps in tested.values() for p in ps])
            for i, points in tested.items():
                held[roots[i]] = held.get(roots[i], True) and all(any(states[p]) for p in points)
        else:
            for i, points in tested.items():
                if held.get(roots[i], True):
                    outers = [o for o in self.partners[i] if o < n]
                    held[roots[i]] = all(self._covered(p, outers) for p in points)
        return [i < n or held[roots[i]] for i in range(len(self.rings))]

    def __init__(
        self,
        outers: list[_Ring],
        inners: list[_Ring],
        relation_id: int,
        *,
        noded: bool = True,
        apart: bool = False,
    ) -> None:
        self.relation_id = relation_id
        self.outers = n = len(outers)
        self.rings = rings = [*outers, *inners]
        self.chains = [_Chains(ring) for ring in rings]
        self.boxes = [_ring_box(ring) for ring in rings]
        self.swept = False
        self.partners = self._find_contacts(apart=apart)
        # Rings stitched from ways that `_node` has not split need it when a vertex of a role
        # lies inside an edge of that role.
        splits = self.contacts.splits.items()
        self.renode = not noded and any(
            (r < n) == (source < n) for (r, _), points in splits for _, source in points
        )
        if self.renode:
            return
        # The blocks of the outer rings and of the inner rings.
        shared: list[list[int]] = []
        for m in self.contacts.meets.values():
            shared += [[r for r in m if r < n], [r for r in m if r >= n]]
        roots = _blocks(len(rings), [rs for rs in shared if len(rs) > 1])
        sizes = Counter(roots)
        self.alone = [sizes[roots[o]] == 1 for o in range(n)]
        # The flip in state on crossing each ring.
        inner = frozenset({0})
        self.flip = [frozenset({0, roots[r] + 1}) if r < n else inner for r in range(len(rings))]
        self.kept = kept = self._held(roots)
        if not all(kept):
            logger.debug(f"relation {relation_id}: dropped inner rings outside the outer rings")
        crossings = [c for c in self.contacts.crossings if kept[c[0][0]] and kept[c[1][0]]]
        # Rounding a crossing off the grid moves it, so the kept rings are snap rounded.
        if not all(exact for *_, exact in crossings):
            self.contacts = _Contacts(n, crossings)
            self.contacts.boxed(self.chains, [r for r in range(len(rings)) if kept[r]])
        else:
            for e, f, point, _ in self.contacts.crossings:
                self.contacts.splits[e].add((point, f[0]))
                self.contacts.splits[f].add((point, e[0]))

    def _joins(self, mask: list[bool]) -> list[Sequence[int]]:
        """Rings in *mask* that touch: pairs, and the rings through each shared vertex."""
        joins: list[Sequence[int]] = [(a, b) for a, b in self.contacts.links if mask[a] and mask[b]]
        for rs in self.contacts.meets.values():
            ms = [r for r in rs if mask[r]]
            joins += [ms] if len(ms) > 1 else []
        return joins

    def _outside(self, point: _Point, members: set[int]) -> _State:
        """The state at *point*, off every ring in *members*, from the other kept rings."""
        state: _State = frozenset()
        for b in {b for a in members for b in self.partners[a]} - members:
            x0, x1, y0, y1 = self.boxes[b]
            inside = x0 <= point[0] <= x1 and y0 <= point[1] <= y1
            if self.kept[b] and inside and self.chains[b].contains(point):
                state ^= self.flip[b]
        return state

    def _groups(self) -> tuple[list[list[int]], set[int]]:
        """Kept rings grouped by the links between them, and the rings with any link."""
        kept = self.kept
        pairs = self._joins(kept)
        groups: dict[int, list[int]] = defaultdict(list)
        for i, root in enumerate(_roots(len(self.rings), pairs)):
            if kept[i]:
                groups[root].append(i)
        return list(groups.values()), {r for pair in pairs for r in pair}

    def polygons(self) -> list[list[_Ring]]:
        """Polygons, shell first, of the fill."""
        shells: list[tuple[_Ring, _Chains | None]] = []
        holes: list[_Ring] = []
        groups, linked = self._groups()
        outside = None
        if self.swept:
            lows = [min(min(self.rings[r]) for r in members) for members in groups]
            states = self._locate([r for members in groups for r in members], lows)
            outside = [states[p] for p in lows]
        for k, members in enumerate(groups):
            if len(members) == 1 and members[0] not in linked:
                # A ring that meets no other is a shell or a hole whole, or bounds nothing.
                (r,) = members
                ring = self.rings[r]
                state = self._outside(ring[0], {r}) if outside is None else outside[k]
                if _filled(state) != _filled(inside := state ^ self.flip[r]):
                    ccw = _area2(ring) > 0
                    if _filled(inside):
                        shells.append((ring if ccw else ring[::-1], self.chains[r]))
                    else:
                        holes.append(ring[::-1] if ccw else ring)
                continue
            paths = [
                (_noded(self.rings[r], r, self.contacts, self.kept), self.flip[r]) for r in members
            ]
            low = min(p for pts, _ in paths for p in pts)
            state = self._outside(low, set(members)) if outside is None else outside[k]
            for loop in _faces(paths, state):
                area = _area2(loop)
                if area > 0:
                    shells.append((loop, None))
                elif area < 0:
                    holes.append(loop)
        return _with_holes(shells, holes, self.relation_id)


def _polygon_geometry(polygons: list[list[_Ring]]) -> dict[str, Any] | None:
    """A Polygon or MultiPolygon of grid *polygons* in degrees; None when there are none."""
    # Dividing by 1e7 gives back each input float of at most 7 decimals.
    coordinates = [
        [[[x / 1e7, y / 1e7] for x, y in ring] for ring in polygon] for polygon in polygons
    ]
    if not coordinates:
        return None
    if len(coordinates) == 1:
        return {"type": "Polygon", "coordinates": coordinates[0]}
    return {"type": "MultiPolygon", "coordinates": coordinates}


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


def _way_to_feature(way: dict[str, Any], *, node_ids: bool = False) -> dict[str, Any] | None:
    tags = way.get("tags") or {}
    geometry = way.get("geometry")
    if not geometry:
        return None  # way outside queried bbox or otherwise empty

    coords = _coords_from_geometry(geometry)
    if len(coords) < 2:
        return None

    area = _is_closed(coords) and _is_area(tags)
    if _jumps(coords, 180) and (not area or _cut_meridian([_grid_way(coords)]) is not None):
        # The cut adds coordinates that no node holds, so the feature gets no node ids.
        shape = _cut_way(coords, way["id"], area=area)
        return None if shape is None else _make_feature("way", way["id"], shape, tags)
    if area:
        shape = {"type": "Polygon", "coordinates": _wound([coords])}
    else:
        shape = {"type": "LineString", "coordinates": coords}
    feature = _make_feature("way", way["id"], shape, tags)
    nodes = way.get("nodes")
    if (
        not node_ids
        or not isinstance(nodes, list)
        or len(nodes) != len(geometry)  # pyright: ignore[reportUnknownArgumentType]
        or not all(type(n) is int for n in nodes)  # pyright: ignore[reportUnknownVariableType]
    ):
        return feature
    ids: list[int] = list(nodes)  # pyright: ignore[reportUnknownArgumentType]
    # Winding can reverse a Polygon's ring, and the ids follow its coordinates.
    if area and shape["coordinates"][0] != coords:
        ids.reverse()
    feature["properties"]["osm_nodes"] = ids
    return feature


# Relation types whose outer and inner member ways bound an area.
_AREA_RELATIONS = frozenset({"multipolygon", "boundary"})


def _relation_ways(relation: dict[str, Any]) -> tuple[list[_Ring], list[_Ring]]:
    """The outer and inner member ways of an area relation on the grid; none for other relations."""
    if (relation.get("tags") or {}).get("type") not in _AREA_RELATIONS:
        return [], []
    ways: dict[str, list[_Ring]] = {"outer": [], "inner": []}
    for member in relation.get("members", []):
        if member.get("type") != "way":
            continue
        member_geom = member.get("geometry")
        if not member_geom:
            continue
        coords = _coords_from_geometry(member_geom)
        if len(coords) < 2:
            continue
        # Members without an explicit role default to "outer" - matches the
        # osmnx + JOSM convention for legacy relations.
        role = member.get("role") or "outer"
        if role in ways:
            ways[role].append(_grid_way(coords))
        else:
            logger.debug(f"relation {relation['id']}: ignoring member with role {role!r}")

    outer, inner = _east_of_180(ways["outer"], ways["inner"])
    return outer, inner


def _relation_fill(relation: dict[str, Any]) -> _EvenOdd | None:
    """The even-odd fill of an area relation's rings; None when it has no outer ring.

    Outer ways whose every edge cancels by parity fill nothing, which is a fill all the same.

    The ways of each role are noded (see `_node`) unless their rings hold each of their
    edges once and no vertex of a role lies inside an edge of that role, when noding would
    change nothing.
    """
    outer_ways, inner_ways = _relation_ways(relation)
    outers = _assemble_rings(outer_ways, log=False)
    inners = _assemble_rings(inner_ways, log=False)
    if all(
        sum(len(ring) - 1 for ring in rings) == sum(len(way) - 1 for way in ways)
        for rings, ways in ((outers, outer_ways), (inners, inner_ways))
    ):
        if not outers:
            return None
        fill = _EvenOdd(outers, inners, relation["id"], noded=False)
        if not fill.renode:
            return fill
    n = len(outer_ways)
    noded, apart = _node([*outer_ways, *inner_ways], n)
    outers = _assemble_rings(noded[:n], relation["id"], "outer")
    if not outers:
        cancels = not _odd_edges(noded[:n]) and any(len(set(way)) > 1 for way in outer_ways)
        return _EvenOdd([], [], relation["id"]) if cancels else None
    inners = _assemble_rings(noded[n:], relation["id"], "inner")
    return _EvenOdd(outers, inners, relation["id"], apart=apart)


def _relation_to_feature(relation: dict[str, Any]) -> dict[str, Any] | None:
    tags = relation.get("tags") or {}
    if (fill := _relation_fill(relation)) is None:
        return None
    polygons = fill.polygons()
    if polygons and any(box[1] > _HALF_TURN for box in fill.boxes):
        polygons = _cut_polygons([ring for polygon in polygons for ring in polygon], relation["id"])
    geometry = _polygon_geometry(polygons)
    return None if geometry is None else _make_feature("relation", relation["id"], geometry, tags)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def _incomplete_ways(element: dict[str, Any]) -> int:
    """Count the way, or a relation's ring member ways, with no geometry or a ``null`` node."""
    if element.get("type") == "way":
        geometries = [element.get("geometry")]
    else:
        geometries = [
            m.get("geometry")
            for m in element.get("members", [])
            if m.get("type") == "way" and (m.get("role") or "outer") in ("outer", "inner")
        ]
    return sum(not geom or not all(map(_is_point, geom)) for geom in geometries)


def _element_to_feature(
    element: dict[str, Any], *, node_ids: bool = False
) -> dict[str, Any] | None:
    """Dispatch a single OSM element to its type-specific converter."""
    el_type = element.get("type")
    if el_type == "node":
        return _node_to_feature(element)
    if el_type == "way":
        return _way_to_feature(element, node_ids=node_ids)
    if el_type == "relation":
        return _relation_to_feature(element)
    return None


class FeatureMerger:
    """Convert Overpass responses one at a time into one deduplicated FeatureCollection.

    Elements are deduplicated by ``(type, id)`` across all responses, so the same way
    appearing in two tile responses is emitted once, at its first position. Each response
    is converted as it is added, so the caller can drop it right away. With *node_ids*,
    each way feature lists its node ids in ``osm_nodes``.
    """

    def __init__(self, *, node_ids: bool = False) -> None:
        self._node_ids = node_ids
        # Per element, the incomplete-way count and feature of its best copy so far, or
        # None while no copy converts.  A complete relation whose outer rings fill nothing
        # keeps the feature None.
        self._best: dict[tuple[str, int], tuple[int, dict[str, Any] | None] | None] = {}

    def add(self, response: dict[str, Any]) -> None:
        """Convert and merge one Overpass response."""
        if remark := response.get("remark"):
            logger.warning(f"Overpass remarked: {remark!r}")
        for el in response.get("elements", []):
            key = (el["type"], el["id"])
            # Copies from other tiles or mirrors can differ at an extract's edge: the copy
            # with the fewest incomplete ring ways that still converts wins, the first on
            # a tie.  A complete relation with an outer ring, or whose outer edges all
            # cancel by parity, wins even when it fills nothing.
            incomplete = _incomplete_ways(el)
            best = self._best.get(key)
            if best is not None and best[0] <= incomplete:
                continue
            feature = _element_to_feature(el, node_ids=self._node_ids)
            if feature is not None or (
                incomplete == 0 and el["type"] == "relation" and _relation_fill(el) is not None
            ):
                self._best[key] = (incomplete, feature)
            else:
                self._best.setdefault(key, None)

    def collection(self) -> dict[str, Any]:
        """Return the merged GeoJSON FeatureCollection dict."""
        features = [best[1] for best in self._best.values() if best and best[1]]
        return {"type": "FeatureCollection", "features": features}


def elements_to_features(responses: list[dict[str, Any]]) -> dict[str, Any]:
    """Convert Overpass responses into a GeoJSON FeatureCollection dict.

    Elements are deduplicated by ``(type, id)`` across all responses (see
    :class:`FeatureMerger`).  Any ``remark`` field present in a response is surfaced via
    the logger.  Orphan member nodes (nodes without tags) and relations other than
    ``type=multipolygon`` and ``type=boundary`` are silently dropped.  The returned dict
    is a valid GeoJSON FeatureCollection:

    >>> fc = elements_to_features(responses)
    >>> import geopandas as gpd
    >>> gdf = gpd.GeoDataFrame.from_features(fc["features"], crs="EPSG:4326")
    """
    merger = FeatureMerger()
    for resp in responses:
        merger.add(resp)
    return merger.collection()
