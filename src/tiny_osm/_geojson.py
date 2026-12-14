"""Convert Overpass API responses into GeoJSON Features.

The Overpass queries built by :mod:`tiny_osm._query` use ``out geom;``,
so every way and every relation member already carries its lat/lon
coordinates inline - no secondary node-ID lookup is needed.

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
"""

from __future__ import annotations

from collections import defaultdict, deque
from itertools import pairwise, takewhile
from math import atan2, floor, isqrt
from typing import TYPE_CHECKING, Any, TypeGuard, cast

if TYPE_CHECKING:
    from collections.abc import Iterator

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


def _is_point(p: object) -> TypeGuard[dict[str, Any]]:
    """Return ``True`` for a node location inside WGS84's range; NaN fails both tests."""
    if not isinstance(p, dict):
        return False
    lon, lat = cast("dict[str, object]", p).get("lon"), cast("dict[str, object]", p).get("lat")
    return (
        isinstance(lon, int | float)
        and isinstance(lat, int | float)
        and not isinstance(lon, bool)
        and not isinstance(lat, bool)
        and -180 <= lon <= 180
        and -90 <= lat <= 90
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


def _is_closed(coords: list[list[float]]) -> bool:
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


def _way_geometry_feature(way: dict[str, Any]) -> dict[str, Any] | None:
    tags = way.get("tags") or {}
    geometry = way.get("geometry")
    if not geometry:
        return None  # way outside queried bbox or otherwise empty

    coords = _coords_from_geometry(geometry)
    if len(coords) < 2:
        return None

    if _is_closed(coords) and _is_area(tags):
        return _make_feature(
            "way",
            way["id"],
            {"type": "Polygon", "coordinates": _wound([coords])},
            tags,
        )
    return _make_feature(
        "way",
        way["id"],
        {"type": "LineString", "coordinates": coords},
        tags,
    )


def _way_to_feature(way: dict[str, Any], *, node_ids: bool = False) -> dict[str, Any] | None:
    feature = _way_geometry_feature(way)
    nodes = way.get("nodes")
    if (
        feature is None
        or not node_ids
        or not isinstance(nodes, list)
        or len(nodes) != len(way["geometry"])  # pyright: ignore[reportUnknownArgumentType]
        or not all(type(n) is int for n in nodes)  # pyright: ignore[reportUnknownVariableType]
    ):
        return feature
    ids: list[int] = list(nodes)  # pyright: ignore[reportUnknownArgumentType]
    geometry = feature["geometry"]
    # Winding can reverse a Polygon's ring, and the ids follow its coordinates.
    if geometry["type"] == "Polygon" and geometry["coordinates"][0] != _coords_from_geometry(
        way["geometry"]
    ):
        ids.reverse()
    feature["properties"]["osm_nodes"] = ids
    return feature


# ---------------------------------------------------------------------------
# Multipolygon ring assembly
# ---------------------------------------------------------------------------


_Ring = list[list[float]]


def _split_at_repeats(ring: list[list[float]]) -> list[list[list[float]]]:
    """Split a closed chain that passes through a vertex twice into simple rings."""
    loops: list[list[list[float]]] = []
    stack: list[list[float]] = []
    position: dict[tuple[float, float], int] = {}
    for point in ring:
        key = (point[0], point[1])
        if key in position:
            start = position[key]
            loops.append([*stack[start:], point])
            for x, y in stack[start + 1 :]:
                del position[x, y]
            del stack[start + 1 :]
        else:
            position[key] = len(stack)
            stack.append(point)
    return loops


def _endpoint(point: list[float]) -> tuple[float, float]:
    return (point[0], point[1])


class _OpenWays:
    """Open ways not yet stitched, indexed by endpoint and kept in input order."""

    def __init__(self, ways: list[_Ring]) -> None:
        self.ways = ways
        self.alive = [True] * len(ways)
        self.first = 0
        # Ids run last to first, so stitched ways pop off the end.
        self.at: dict[tuple[float, float], list[int]] = defaultdict(list)
        self.between: dict[tuple[tuple[float, float], tuple[float, float]], list[int]]
        self.between = defaultdict(list)
        for i in reversed(range(len(ways))):
            a, b = _endpoint(ways[i][0]), _endpoint(ways[i][-1])
            self.at[a].append(i)
            self.at[b].append(i)
            self.between[min(a, b), max(a, b)].append(i)

    def pop_first(self) -> _Ring | None:
        while self.first < len(self.ways) and not self.alive[self.first]:
            self.first += 1
        return None if self.first == len(self.ways) else self.take(self.first)

    def take(self, i: int) -> _Ring:
        self.alive[i] = False
        return self.ways[i]

    def _first_alive(self, ids: list[int] | None) -> int | None:
        while ids and not self.alive[ids[-1]]:
            ids.pop()
        return ids[-1] if ids else None

    def next_for(self, head: list[float], tail: list[float]) -> int | None:
        """The way to join: one that closes the chain, else one at its tail, else its head."""
        h, t = _endpoint(head), _endpoint(tail)
        for ids in (self.between.get((min(h, t), max(h, t))), self.at.get(t), self.at.get(h)):
            if (i := self._first_alive(ids)) is not None:
                return i
        return None


_Edge = tuple[float, float, float, float, int]


class _Spans:
    """A centered interval tree over edges' x extents, for the edges that span an x."""

    def __init__(self, edges: list[_Edge]) -> None:
        ends = sorted(x for e in edges for x in (e[0], e[2]))
        self.center = ends[len(ends) // 2]
        mid = [e for e in edges if min(e[0], e[2]) <= self.center <= max(e[0], e[2])]
        self.by_left = sorted(mid, key=lambda e: min(e[0], e[2]))
        self.by_right = sorted(mid, key=lambda e: max(e[0], e[2]), reverse=True)
        left = [e for e in edges if max(e[0], e[2]) < self.center]
        right = [e for e in edges if min(e[0], e[2]) > self.center]
        self.left = _Spans(left) if left else None
        self.right = _Spans(right) if right else None

    def spanning(self, x: float) -> Iterator[_Edge]:
        node: _Spans | None = self
        while node is not None:
            if x < node.center:
                yield from takewhile(lambda e: min(e[0], e[2]) <= x, node.by_left)
                node = node.left
            elif x > node.center:
                yield from takewhile(lambda e: max(e[0], e[2]) >= x, node.by_right)
                node = node.right
            else:
                yield from node.by_left
                node = None


class _Edges:
    """A ring's edges bucketed into horizontal bands, so a point test reads one band.

    The point tests use the same arithmetic as a scan over every edge, so a point on an
    edge, or a hair off one, gets the same answer.
    """

    def _band(self, y: float) -> int:
        return min(self.n - 1, max(0, int((y - self.ymin) / self.height)))

    def __init__(self, ring: _Ring) -> None:
        xs = [p[0] for p in ring]
        ys = [p[1] for p in ring]
        self.xmin, self.xmax, self.ymin, self.ymax = min(xs), max(xs), min(ys), max(ys)
        self.n = max(1, isqrt(len(ring)))
        self.height = (self.ymax - self.ymin) / self.n or 1.0
        self.bands: list[list[_Edge]] = [[] for _ in range(self.n)]
        for k, ((x0, y0), (x1, y1)) in enumerate(pairwise(ring)):
            for band in range(self._band(min(y0, y1)), self._band(max(y0, y1)) + 1):
                self.bands[band].append((x0, y0, x1, y1, k))
        # Horizontal edges never cross a ray, and many can share one band, so the point-on-edge
        # test finds a band's edges by x extent, through a tree built on first use.
        self.sloped = [[e for e in band if e[1] != e[3]] for band in self.bands]
        self.spans: dict[int, _Spans] = {}

    def edges_through(self, point: list[float]) -> list[int]:
        """Indexes of the edges that *point* lies on, the first edge being 0."""
        x, y = point
        if not (self.xmin <= x <= self.xmax and self.ymin <= y <= self.ymax):
            return []  # exact: a point on an edge lies between its endpoints
        band = self._band(y)
        if not self.bands[band]:
            return []
        if band not in self.spans:
            self.spans[band] = _Spans(self.bands[band])
        # A point computed on a sloping edge rounds to within a few ulps of it.
        return [
            k
            for x0, y0, x1, y1, k in self.spans[band].spanning(x)
            if min(y0, y1) <= y <= max(y0, y1)
            and abs((x1 - x0) * (y - y0) - (y1 - y0) * (x - x0))
            <= (abs(x1 - x0) + abs(y1 - y0)) * (abs(x0) + abs(y0) + abs(x1) + abs(y1)) * 2**-50
        ]

    def touches(self, point: list[float]) -> bool:
        """Return ``True`` if *point* lies on an edge."""
        return bool(self.edges_through(point))

    def contains(self, point: list[float]) -> bool:
        """Ray-casting point-in-ring test."""
        x, y = point
        inside = False
        if not self.ymin <= y <= self.ymax:
            return False
        for x0, y0, x1, y1, _ in self.sloped[self._band(y)]:
            if ((y1 > y) != (y0 > y)) and (x < (x0 - x1) * (y - y1) / (y0 - y1) + x1):
                inside = not inside
        return inside


def _ring_holds(
    outer: _Ring | _Edges,
    inner: _Ring,
    touching: list[list[float]] | None = None,
) -> bool:
    """Return ``True`` if *inner* lies inside *outer*.

    Vertices on *outer*'s edge prove nothing either way, so at least one vertex must
    lie strictly inside and none strictly outside.  *touching* lists *inner*'s vertices
    on *outer*'s edges when the caller has them.
    """
    edges = outer if isinstance(outer, _Edges) else _Edges(outer)
    if touching is None:
        touching = [p for p in inner[:-1] if edges.touches(p)]
    on_edge = {_endpoint(p) for p in touching}
    off_edge = [p for p in inner[:-1] if _endpoint(p) not in on_edge]
    if not off_edge and _signed_area(inner):  # every vertex on outer's edge after a cut
        midpoints = ([(a[0] + b[0]) / 2, (a[1] + b[1]) / 2] for a, b in pairwise(inner))
        off_edge = [m for m in midpoints if not edges.touches(m)]
    return bool(off_edge) and all(edges.contains(p) for p in off_edge)


def _holder(edges: list[_Edges], inner: _Ring) -> tuple[int, list[list[float]]] | None:
    """First ring in *edges* that holds *inner*, as its index and *inner*'s vertices on its edges."""
    xmin, xmax = min(p[0] for p in inner), max(p[0] for p in inner)
    ymin, ymax = min(p[1] for p in inner), max(p[1] for p in inner)
    for i, outer in enumerate(edges):
        if not (
            outer.xmin <= xmin and xmax <= outer.xmax and outer.ymin <= ymin and ymax <= outer.ymax
        ):
            continue
        touching = [p for p in inner[:-1] if outer.touches(p)]
        if _ring_holds(outer, inner, touching):
            return i, touching
    return None


def _add_loops(chain: _Ring, rings: list[_Ring], nested: list[tuple[_Ring, _Ring]]) -> None:
    """Split closed *chain* at repeated vertices.

    A loop inside a sibling loop goes to *nested* as ``(loop, sibling)``.
    """
    loops = [ring for ring in _split_at_repeats(chain) if _is_closed(ring)]
    for ring in loops:
        sibling = next((o for o in loops if o is not ring and _ring_holds(o, ring)), None)
        if sibling is None:
            rings.append(ring)
        else:
            nested.append((ring, sibling))


def _split_nested(
    nested: list[tuple[_Ring, _Ring]], others: list[_Ring]
) -> tuple[list[_Ring], list[_Ring]]:
    """Split nested loops into those that keep their member's role and those that flip it.

    A loop inside a sibling loop bounds the other side (a hole in a shell), unless one of
    *others*, the rings of the other role, lies between the two.
    """
    keep: list[_Ring] = []
    flip: list[_Ring] = []
    for loop, sibling in nested:
        between = any(_ring_holds(sibling, r) and _ring_holds(r, loop) for r in others)
        (keep if between else flip).append(loop)
    return keep, flip


def _assemble_rings(ways: list[_Ring]) -> tuple[list[_Ring], list[tuple[_Ring, _Ring]]]:
    """Stitch a list of way coordinate sequences into closed rings.

    Open ways are joined by shared endpoints, preferring a way that closes the chain,
    then one at its tail, so rings that touch at a vertex stay apart.  A closed way or
    chain that passes through a vertex twice is split there, and a loop that lies inside
    another loop of the same chain comes back in the second list with that loop.
    Fragments that cannot be closed are logged and dropped.
    """
    closed: list[_Ring] = []
    nested: list[tuple[_Ring, _Ring]] = []
    remaining: list[list[list[float]]] = []
    for way in ways:
        if len(way) < 2:
            continue
        if _is_closed(way):
            _add_loops(way, closed, nested)
        else:
            remaining.append(way)

    open_ways = _OpenWays(remaining)
    while (first := open_ways.pop_first()) is not None:
        chain = deque(first)
        while chain[0] != chain[-1] and (i := open_ways.next_for(chain[0], chain[-1])) is not None:
            way = open_ways.take(i)
            if way[0] == chain[-1]:
                chain.extend(way[1:])
            elif way[-1] == chain[-1]:
                chain.extend(reversed(way[:-1]))
            elif way[-1] == chain[0]:
                chain.extendleft(reversed(way[:-1]))
            else:
                chain.extendleft(way[1:])
        if chain[0] == chain[-1]:
            _add_loops(list(chain), closed, nested)
        else:
            logger.debug(f"multipolygon fragment with {len(chain)} points could not close")
    return closed, nested


def _ring_area(ring: list[list[float]]) -> float:
    """Absolute shoelace area of a closed ring."""
    return abs(_signed_area(ring))


def _edge(a: list[float], b: list[float]) -> frozenset[tuple[float, float]]:
    return frozenset(((a[0], a[1]), (b[0], b[1])))


def _with_vertices(ring: list[list[float]], points: list[list[float]]) -> list[list[float]]:
    """*ring* with each of *points* that lies inside one of its edges inserted there."""
    edges = _Edges(ring)
    on_edge: dict[int, list[list[float]]] = defaultdict(list)
    for p in points:
        for k in edges.edges_through(p):
            if p not in (ring[k], ring[k + 1]):
                on_edge[k].append(p)
    refined = [ring[0]]
    for k, (a, b) in enumerate(pairwise(ring)):
        between = sorted(on_edge.get(k, []), key=lambda p: abs(p[0] - a[0]) + abs(p[1] - a[1]))
        refined += [*between, b]
    return refined


def _split_at_contacts(outer: _Ring, inner: _Ring) -> list[_Ring] | None:
    """Pieces of *outer* minus *inner* when the two rings meet only at vertices.

    The pieces are the cycles of *outer* run counterclockwise and *inner* clockwise,
    taking the outgoing edge that turns furthest left where the rings meet.
    """
    edges = [
        (a, b)
        for ring, ccw in ((outer, True), (inner, False))
        for a, b in pairwise(ring if (_signed_area(ring) > 0) == ccw else ring[::-1])
    ]
    starts: dict[tuple[float, float], list[int]] = defaultdict(list)
    for k, (a, _) in enumerate(edges):
        starts[_endpoint(a)].append(k)

    def turn(k: int, m: int) -> float:
        (a, b), c = edges[k], edges[m][1]
        ux, uy, vx, vy = b[0] - a[0], b[1] - a[1], c[0] - b[0], c[1] - b[1]
        return atan2(ux * vy - uy * vx, ux * vx + uy * vy)

    after = [max(starts[_endpoint(b)], key=lambda m: turn(k, m)) for k, (_, b) in enumerate(edges)]
    if len(set(after)) < len(edges):
        return None
    pieces: list[_Ring] = []
    seen = [False] * len(edges)
    for first in range(len(edges)):
        ring: _Ring = []
        k = first
        while not seen[k]:
            seen[k] = True
            ring.append(edges[k][0])
            k = after[k]
        if ring:
            pieces.append([*ring, ring[0]])
    return pieces if all(_signed_area(p) > 0 for p in pieces) else None


def _cut_shared_edges(
    outer: list[list[float]], inner: list[list[float]], touching: list[list[float]]
) -> list[list[list[float]]] | None:
    """Rings of *outer* minus *inner* when they share an edge or split it, else ``None``.

    A hole on its shell's boundary is an invalid polygon, so the shared edges cancel
    and the remaining edges of both rings re-stitch into the shell's new boundary.
    Each ring first gains the other's vertices that lie on its edges (*touching* holds
    *inner*'s), so a shared stretch cancels however the two ways split it.
    """
    if len(touching) < 2:
        return None  # an edge on the shell, or a split, needs two hole vertices on it
    outer = _with_vertices(outer, touching)
    inner = _with_vertices(inner, outer[:-1])
    shared = {_edge(a, b) for a, b in pairwise(outer)} & {_edge(a, b) for a, b in pairwise(inner)}
    if not shared:  # the hole meets the shell at two or more points, which split it
        if (pieces := _split_at_contacts(outer, inner)) is None:
            logger.debug(f"a hole meeting its shell at {len(touching)} points could not split it")
        return pieces
    segments = [
        [a, b] for ring in (outer, inner) for a, b in pairwise(ring) if _edge(a, b) not in shared
    ]
    rings, nested = _assemble_rings(segments)
    return None if nested else rings


def _merge_group(group: list[_Ring]) -> list[_Ring] | None:
    """Union of edge-sharing rings, or ``None`` if they overlap or enclose a gap."""
    areas = [_signed_area(ring) for ring in group]
    directed: dict[tuple[tuple[float, float], tuple[float, float]], _Ring] = {}
    for ring, area in zip(group, areas, strict=True):
        for a, b in pairwise(ring if area > 0 else ring[::-1]):
            key = (_endpoint(a), _endpoint(b))
            if key in directed:
                return None  # counterclockwise rings run a shared edge one way only if they overlap
            directed[key] = [a, b]
    segments = [seg for (a, b), seg in directed.items() if (b, a) not in directed]
    rings, nested = _assemble_rings(segments)
    # An enclosed gap adds its area twice: once in the outer boundary, once as its own ring.
    total = sum(map(abs, areas))
    if (
        nested
        or sum(len(r) - 1 for r in rings) != len(segments)
        or abs(sum(map(_ring_area, rings)) - total) > total * 1e-9
    ):
        return None
    return rings


def _touching_boxes(boxes: list[tuple[float, float, float, float]]) -> list[tuple[int, int]]:
    """Pairs of boxes ``(xmin, xmax, ymin, ymax)`` that overlap or touch.

    A sweep in x keeps the open boxes in rows about one box tall, so a box meets only the
    open boxes in its own rows. The sweep runs in y instead when boxes then cross fewer rows.
    """

    def crossings(lo: int) -> tuple[int, float]:
        sizes = sorted(b[lo + 1] - b[lo] for b in boxes)
        span = max(b[lo + 1] for b in boxes) - min(b[lo] for b in boxes)
        size = max(sizes[len(sizes) // 2], span / len(boxes)) or 1.0
        return sum(floor(b[lo + 1] / size) - floor(b[lo] / size) for b in boxes), size

    (crossed, height), (crossed_in_y, width) = crossings(2), crossings(0)
    if crossed_in_y < crossed:
        boxes, height = [(y0, y1, x0, x1) for x0, x1, y0, y1 in boxes], width
    rows: dict[int, list[int]] = defaultdict(list)
    pairs: list[tuple[int, int]] = []
    for i in sorted(range(len(boxes)), key=lambda i: boxes[i][0]):
        x0, _, y0, y1 = boxes[i]
        first = floor(y0 / height)
        for row in range(first, floor(y1 / height) + 1):
            open_boxes = rows[row] = [j for j in rows[row] if boxes[j][1] >= x0]
            pairs += [
                (i, j)
                for j in open_boxes
                if boxes[j][2] <= y1
                and y0 <= boxes[j][3]
                and max(first, floor(boxes[j][2] / height)) == row  # the pair's first shared row
            ]
            open_boxes.append(i)
    return pairs


def _vertices_on_others(rings: list[_Ring], keys: list[int | None]) -> dict[int, list[list[float]]]:
    """For each ring that touches another of the same key, the other's vertices on its edges."""
    boxes = [
        (min(p[0] for p in r), max(p[0] for p in r), min(p[1] for p in r), max(p[1] for p in r))
        for r in rings
    ]
    edges: dict[int, _Edges] = {}
    on: dict[int, dict[tuple[float, float], list[float]]] = {}
    for i, j in _touching_boxes(boxes) if rings else []:
        if keys[i] is None or keys[i] != keys[j]:
            continue
        for a, b in ((i, j), (j, i)):
            bx0, bx1, by0, by1 = boxes[a]
            near = [p for p in rings[b][:-1] if bx0 <= p[0] <= bx1 and by0 <= p[1] <= by1]
            if near and a not in edges:
                edges[a] = _Edges(rings[a])
            if touching := {_endpoint(p): p for p in near if edges[a].touches(p)}:
                on.setdefault(a, {}).update(touching)
                on.setdefault(b, {})
    return {i: list(points.values()) for i, points in on.items()}


def _edge_groups(rings: dict[int, _Ring], keys: list[int | None]) -> list[list[int]]:
    """Groups of two or more *rings* of one key linked by shared edges, by ascending index."""
    owner: dict[tuple[int | None, frozenset[tuple[float, float]]], int] = {}
    links: dict[int, set[int]] = defaultdict(set)
    for i, ring in rings.items():
        for a, b in pairwise(ring):
            if (j := owner.setdefault((keys[i], _edge(a, b)), i)) != i:
                links[i].add(j)
                links[j].add(i)
    groups: list[list[int]] = []
    seen: set[int] = set()
    for i in sorted(links):
        if i not in seen:
            seen.add(i)
            group, stack = [i], [i]
            while stack:
                for j in links[stack.pop()] - seen:
                    seen.add(j)
                    group.append(j)
                    stack.append(j)
            groups.append(sorted(group))
    return groups


def _merge_adjacent(
    holes: list[_Ring], holders: list[int | None], shells: list[_Edges]
) -> list[_Ring]:
    """*holes* with those of one shell that share an edge merged, as holes touch only at points.

    Each hole first gains the vertices of the others that lie on its edges, so a shared
    stretch cancels however the ways split it.  *holders* gives each hole's shell index.
    """
    refined = {
        i: _with_vertices(holes[i], pts) for i, pts in _vertices_on_others(holes, holders).items()
    }
    merged: dict[int, list[_Ring]] = {}
    for group in _edge_groups(refined, holders):
        shell = shells[holders[group[0]] or 0]
        union = _merge_group([refined[i] for i in group])
        # A union that fills its shell would leave the shell unplaced, so keep the holes apart.
        if union is not None and all(_ring_holds(shell, ring) for ring in union):
            merged |= {key: [] for key in group}
            merged[group[0]] = union
    return [ring for i, r in enumerate(holes) for ring in merged.get(i, [r])]


def _build_polygons(
    outer_rings: list[list[list[float]]], inner_rings: list[list[list[float]]], relation_id: int
) -> list[list[list[list[float]]]]:
    """Give each inner ring to the innermost outer ring that holds it."""
    # Smallest shell first, so a hole goes to the innermost shell around it (a pond on
    # an island in a lake). An island whose shell is the lake's hole holds no vertex of
    # that hole strictly inside, so the hole passes on to the lake.
    outers = sorted(outer_rings, key=_ring_area)
    edges = [_Edges(ring) for ring in outers] if inner_rings else []
    # Holes merge only within their shell: holes of two shells that share an edge stay apart.
    holders = [None if (f := _holder(edges, inner)) is None else f[0] for inner in inner_rings]
    inner_rings = _merge_adjacent(inner_rings, holders, edges)
    placed: list[tuple[list[list[float]], int | None]] = []
    cut = True
    while cut:  # a cut can put another hole on its shell, so place the rest until none cuts
        placed, cut = [], False
        for inner in inner_rings:
            found = _holder(edges, inner)
            pieces = None if found is None else _cut_shared_edges(outers[found[0]], inner, found[1])
            if found is None or pieces is None:
                placed.append((inner, None if found is None else found[0]))
            else:
                outers[found[0] : found[0] + 1] = pieces
                edges[found[0] : found[0] + 1] = [_Edges(ring) for ring in pieces]
                cut = True
        if cut:
            order = sorted(range(len(outers)), key=lambda i: _ring_area(outers[i]))
            outers, edges = [outers[i] for i in order], [edges[i] for i in order]
            inner_rings = [inner for inner, _ in placed]

    polygons = [[ring] for ring in outers]
    for inner, idx in placed:
        if idx is None:
            logger.debug(f"relation {relation_id}: inner ring lies in no outer ring")
        else:
            polygons[idx].append(inner)
    return polygons


# Relation types whose outer and inner member ways bound an area.
_AREA_RELATIONS = frozenset({"multipolygon", "boundary"})


def _relation_to_feature(relation: dict[str, Any]) -> dict[str, Any] | None:
    tags = relation.get("tags") or {}
    if tags.get("type") not in _AREA_RELATIONS:
        return None

    ways: dict[str, list[list[list[float]]]] = {"outer": [], "inner": []}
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
            ways[role].append(coords)
        else:
            logger.debug(f"relation {relation['id']}: ignoring member with role {role!r}")

    outer_rings, outer_nested = _assemble_rings(ways["outer"])
    inner_rings, inner_nested = _assemble_rings(ways["inner"])
    outer_keep, outer_flip = _split_nested(outer_nested, inner_rings)
    inner_keep, inner_flip = _split_nested(inner_nested, outer_rings)
    outer_rings = [*outer_rings, *outer_keep, *inner_flip]
    inner_rings = [*inner_rings, *inner_keep, *outer_flip]
    if not outer_rings:
        return None
    polygons = [
        _wound(rings) for rings in _build_polygons(outer_rings, inner_rings, relation["id"])
    ]
    if not polygons:
        return None
    if len(polygons) == 1:
        return _make_feature(
            "relation",
            relation["id"],
            {"type": "Polygon", "coordinates": polygons[0]},
            tags,
        )
    return _make_feature(
        "relation",
        relation["id"],
        {"type": "MultiPolygon", "coordinates": polygons},
        tags,
    )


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
        # None while no copy converts.
        self._best: dict[tuple[str, int], tuple[int, dict[str, Any]] | None] = {}

    def add(self, response: dict[str, Any]) -> None:
        """Convert and merge one Overpass response."""
        if remark := response.get("remark"):
            logger.warning(f"Overpass remarked: {remark!r}")
        for el in response.get("elements", []):
            key = (el["type"], el["id"])
            # Copies from other tiles or mirrors can differ at an extract's edge: the copy
            # with the fewest incomplete ring ways that still converts wins, the first on
            # a tie.
            incomplete = _incomplete_ways(el)
            best = self._best.get(key)
            if best is not None and best[0] <= incomplete:
                continue
            if (feature := _element_to_feature(el, node_ids=self._node_ids)) is not None:
                self._best[key] = (incomplete, feature)
            else:
                self._best.setdefault(key, None)

    def collection(self) -> dict[str, Any]:
        """Return the merged GeoJSON FeatureCollection dict."""
        features = [best[1] for best in self._best.values() if best is not None]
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
