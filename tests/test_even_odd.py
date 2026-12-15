"""Multipolygon assembly checked against a shapely reference of the even-odd rule.

Both sides see the rings on the 1e-7 degree grid, and the reference works in its integer
units, where shapely's predicates are exact too.  shapely is a test-only dependency:
``tiny_osm`` never imports it (D-03, D-10).
"""

from __future__ import annotations

import math
import random
from itertools import islice, pairwise, permutations, product
from typing import TYPE_CHECKING, Any

import pytest
import shapely
from shapely.geometry import LinearRing, LineString, MultiPolygon, Point, Polygon, shape

from tiny_osm._fill import _node
from tiny_osm._geojson import _relation_fill, _relation_to_feature, _relation_ways
from tiny_osm._grid import _angle_key
from tiny_osm._stitch import _paths, _Walks

if TYPE_CHECKING:
    from collections.abc import Iterator

_Coords = list[tuple[float, float]]
_UNITS = 1e14  # grid units squared in a square degree


def _relation(members: list[tuple[str, _Coords]]) -> dict[str, Any]:
    return {
        "type": "relation",
        "id": 1,
        "tags": {"type": "multipolygon"},
        "members": [
            {
                "type": "way",
                "ref": i,
                "role": role,
                "geometry": [{"lon": x, "lat": y} for x, y in way],
            }
            for i, (role, way) in enumerate(members)
        ],
    }


# ---------------------------------------------------------------------------
# The reference: even-odd fill of the outers and the held inners, clipped to the outer cover
# ---------------------------------------------------------------------------

_Grid = list[tuple[int, int]]


def _area(ring: _Grid) -> Any:
    """The area a ring bounds, without the edges that a spike or fold leaves over."""
    parts = shapely.get_parts(shapely.make_valid(Polygon(ring)))
    return shapely.union_all([p for p in parts if p.geom_type in ("Polygon", "MultiPolygon")])


def _relation_rings(relation: dict[str, Any]) -> tuple[list[_Grid], list[_Grid]]:
    """The outer and the inner rings that the code fills, in grid units."""
    fill = _relation_fill(relation)
    rings = [] if fill is None else fill.rings
    n = 0 if fill is None else fill.outers
    return rings[:n], rings[n:]


def _rings_by_role(
    relation: dict[str, Any],
) -> tuple[list[tuple[Polygon, _Grid]], list[tuple[Polygon, _Grid]]]:
    """The outer and the inner areas with their rings, in grid units."""

    def areas(rings: list[_Grid]) -> list[tuple[Polygon, _Grid]]:
        pairs = [(_area(r), r) for r in rings]
        return [(p, r) for p, r in pairs if not p.is_empty]

    outers, inners = _relation_rings(relation)
    return areas(outers), areas(inners)


def _meetings(rings: list[_Grid]) -> dict[tuple[int, int], set[int]]:
    """The rings through each vertex and each crossing, a ring with itself included.

    A crossing rounds to the nearest grid point, half up, as the code rounds it.
    """
    at: dict[tuple[int, int], set[int]] = {}
    for i, ring in enumerate(rings):
        for p in ring:
            at.setdefault(p, set()).add(i)
    lines = [LineString(r) for r in rings]
    for i, j in product(range(len(rings)), repeat=2):
        if i <= j:
            meet = shapely.node(lines[i]) if i == j else lines[i].intersection(lines[j])
            for x, y in shapely.get_coordinates(meet):
                at.setdefault((math.floor(x + 0.5), math.floor(y + 0.5)), set()).update((i, j))
    return at


def _shared_graph(rings: list[_Grid]) -> dict[Any, set[Any]]:
    """The graph of the rings and the points where rings meet."""
    at = _meetings(rings)
    graph: dict[Any, set[Any]] = {i: set() for i in range(len(rings))}
    for p, rs in at.items():
        if len(rs) > 1:
            graph[p] = set(rs)
            for r in rs:
                graph[r].add(p)
    return graph


def _reach(graph: dict[Any, set[Any]], start: int, cut: Any) -> set[Any]:
    seen, todo = {start}, [start]
    while todo:
        for w in graph[todo.pop()] - seen - {cut}:
            seen.add(w)
            todo.append(w)
    return seen


def _blocks(rings: list[_Grid]) -> list[list[int]]:
    """Indices of *rings*, grouped into blocks: rings that no single vertex or ring separates."""
    graph = _shared_graph(rings)
    group = list(range(len(rings)))
    for a in range(len(rings)):
        near = _reach(graph, a, None)
        for b in range(a + 1, len(rings)):
            if b in near and all(b in _reach(graph, a, x) for x in near - {a, b}):
                group = [group[a] if g == group[b] else g for g in group]
    groups: dict[int, list[int]] = {}
    for i, g in enumerate(group):
        groups.setdefault(g, []).append(i)
    return list(groups.values())


def _holders(inners: list[_Grid], outers: list[Polygon]) -> list[list[int]]:
    """For each inner ring, the outers that none of its vertices lies strictly outside."""
    tree = shapely.STRtree(outers)
    return [
        [
            int(j)
            for j in tree.query(LinearRing(ring), predicate="intersects")
            if all(outers[int(j)].covers(Point(x, y)) for x, y in ring)
        ]
        for ring in inners
    ]


def _even_odd(polygons: list[Polygon]) -> Any:
    lines = shapely.union_all([p.boundary for p in polygons])
    faces = shapely.get_parts(shapely.polygonize(shapely.get_parts(lines)))
    tree = shapely.STRtree(polygons)
    face_index, _ = tree.query(shapely.point_on_surface(faces), predicate="within")
    counts = [0] * len(faces)
    for i in face_index:
        counts[int(i)] += 1
    return shapely.union_all([f for f, c in zip(faces, counts, strict=True) if c % 2])


def _reference(relation: dict[str, Any]) -> Any:
    outer_pairs, inners = _rings_by_role(relation)
    if not outer_pairs:
        return None
    outers = [p for p, _ in outer_pairs]
    # Each block of outer rings covers its points of odd parity.
    groups = _blocks([r for _, r in outer_pairs])
    cover = shapely.union_all([_even_odd([outers[i] for i in group]) for group in groups])
    lines = shapely.union_all([LineString(r) for _, r in outer_pairs])
    meets = _meetings([r for _, r in inners])

    def corners(i: int) -> list[Point]:
        """The points where inner ring *i* turns, meets another ring, or crosses a ring."""
        ring = inners[i][1]
        others = {p for r in [*outer_pairs, *inners] if r[1] is not ring for p in r[1]}
        triples = zip([ring[-2], *ring[:-2]], ring[:-1], ring[1:], strict=True)
        crossings = [Point(p) for p, rs in meets.items() if i in rs and p not in ring]
        return crossings + [
            Point(p) for a, p, b in triples if p in others or LineString([a, b]).disjoint(Point(p))
        ]

    def held(group: list[int]) -> bool:
        return all(cover.covers(p) or lines.intersects(p) for i in group for p in corners(i))

    kept = [inners[i] for g in _blocks([r for _, r in inners]) if held(g) for i in g]
    fill = None
    every = outers + [p for p, _ in kept]
    if all(p.geom_type == "Polygon" and not p.interiors for p in every):
        holders = _holders([r for _, r in kept], outers)
        if all(len(h) == 1 for h in holders):
            holes: list[list[Any]] = [[] for _ in outers]
            for (p, _), h in zip(kept, holders, strict=True):
                holes[h[0]].append(p.exterior)
            direct = MultiPolygon(
                [Polygon(o.exterior, hs) for o, hs in zip(outers, holes, strict=True)]
            )
            fill = direct if direct.is_valid else None
    if fill is None:
        fill = shapely.make_valid(shapely.intersection(_even_odd(every), cover))
    parts = [
        q
        for part in shapely.get_parts(fill)
        for q in shapely.get_parts(part)
        if q.geom_type == "Polygon" and not q.is_empty
    ]
    return MultiPolygon(parts) if parts else None


def _grid_shape(geometry: dict[str, Any]) -> Any:
    """A GeoJSON geometry in grid units, where its coordinates are integers."""
    return shapely.transform(shape(geometry), lambda c: (c * 1e7).round())


def _snap_slack(relation: dict[str, Any]) -> float:
    """Twice the length of the rings when edges properly cross, and 0 otherwise.

    Rounding crossings to the grid moves each edge less than a unit, and the fill by less.
    """
    outers, inners = _relation_rings(relation)
    rings = outers + inners
    vertices = {p for ring in rings for p in ring}
    lines = [LineString(ring) for ring in rings]
    noded = shapely.get_coordinates(shapely.union_all(lines)).tolist()
    return 0.0 if all(tuple(c) in vertices for c in noded) else 2 * sum(r.length for r in lines)


def _check(relation: dict[str, Any], expected: Any) -> Any:
    """Check the fill against *expected*, in grid units, and return it."""
    feature = _relation_to_feature(relation)
    got = Polygon() if feature is None else _grid_shape(feature["geometry"])
    # RFC 7946: shells counterclockwise, holes clockwise.
    assert all(
        p.exterior.is_ccw and not any(r.is_ccw for r in p.interiors)
        for p in shapely.get_parts(got)
        if not p.is_empty
    )
    assert got.is_valid, shapely.is_valid_reason(got)
    want = Polygon() if expected is None else expected
    slack = _snap_slack(relation)
    assert got.symmetric_difference(want).area <= 1e-9 * want.area + slack
    # Rounding can collapse a fill thinner than a grid unit.
    assert slack or (feature is None) == (expected is None)
    return got


# ---------------------------------------------------------------------------
# Reproducers: (name, outers, inners, area), each over up to 120 member orders
# ---------------------------------------------------------------------------


def _close(points: _Coords) -> _Coords:
    return [*points, points[0]]


def _box(x0: float, y0: float, x1: float, y1: float) -> _Coords:
    return _close([(x0, y0), (x1, y0), (x1, y1), (x0, y1)])


def _square(a: float, b: float) -> _Coords:
    return _box(a, a, b, b)


_U_HOLE = _close([(1, 1), (5, 1), (5, 4), (4, 4), (4, 2), (2, 2), (2, 4), (1, 4)])
_U_SHELL = [(0, 0), (4, 0), (4, 6), (3.5, 6), (3.5, 2), (0.5, 2), (0.5, 6), (0, 6), (0, 0)]
_REPRODUCERS = [
    ("holes sharing an edge merge", [_square(0, 4)], [_box(1, 1, 2, 2), _box(2, 1, 3, 2)], 14),
    (
        "holes on the edge two shells share",
        [_square(0, 4), _box(4, 0, 8, 4)],
        [
            _box(2, 1, 3, 3),
            _close([(4, 0), (4, 4), (3, 3), (3, 1)]),
            _close([(4, 0), (5, 1), (5, 3), (4, 4)]),
            _box(5, 1, 6, 3),
        ],
        22,
    ),
    (
        "diamond touching its shell at 4 points",
        [_square(0, 4)],
        [_close([(0, 2), (2, 0), (4, 2), (2, 4)])],
        8,
    ),
    ("collinear diamond", [_square(0, 4)], [_close([(0, 2), (1, 1), (2, 0), (4, 2), (2, 4)])], 8),
    (
        "hole meeting a notch",
        [_square(0, 4)],
        [_close([(2, 2), (4, 3), (2, 4), (0, 3)]), _box(1, 0, 3, 2)],
        8,
    ),
    ("U hole and cap enclose a gap", [_square(0, 6)], [_U_HOLE, _box(1, 4, 5, 5)], 24),
    (
        "island sharing an edge with a notch",
        [_square(0, 6)],
        [_box(0, 1, 4, 5), _box(1, 1, 2, 2)],
        21,
    ),
    ("inner in an exterior recess", [_U_SHELL], [_box(0.5, 2, 3.5, 6), _box(1, 0, 2, 1)], 11),
    ("duplicate island", [_square(0, 6)], [_box(0, 1, 4, 5), _square(2, 3), _square(2, 3)], 20),
    (
        "filled island inside a hole",
        [_square(0, 10), _square(2, 8), _square(3, 4)],
        [_square(1, 9), _box(2, 2, 5, 8), _box(5, 2, 8, 8)],
        37,
    ),
    (
        "holes fill a shell around an island",
        [_box(0, 0, 4, 2), _box(0.5, 0.5, 1.5, 1.5)],
        [_box(0, 0, 2, 2), _box(2, 0, 4, 2)],
        1,
    ),
    ("concentric inner squares", [_square(0, 10)], [_square(1, 9), _square(3, 7)], 52),
    ("inner with a vertex outside its outer", [_square(0, 10)], [_box(2, 2, 11, 6)], 100),
    ("inner across the gap of a U", [_U_SHELL], [_box(0.25, 3, 3.75, 5)], 11),
    (
        "U hole and cap as open ways",
        [_square(0, 6)],
        [
            [(1, 4), (1, 1), (5, 1), (5, 4)],
            [(5, 4), (4, 4), (4, 2), (2, 2), (2, 4), (1, 4)],
            [(1, 4), (1, 5), (5, 5), (5, 4)],
            [(1, 4), (2, 4), (4, 4), (5, 4)],
        ],
        24,
    ),
]


@pytest.mark.parametrize(
    ("outers", "inners", "area"), [c[1:] for c in _REPRODUCERS], ids=[c[0] for c in _REPRODUCERS]
)
def test_reproducer_in_every_member_order(outers, inners, area):
    members = [("outer", w) for w in outers] + [("inner", w) for w in inners]
    for order in islice(permutations(members), 120):
        relation = _relation(list(order))
        expected = _reference(relation)
        assert expected is not None
        assert expected.area == pytest.approx(area * _UNITS)
        _check(relation, expected)


# ---------------------------------------------------------------------------
# Random relations
# ---------------------------------------------------------------------------


def _rect(
    rng: random.Random, x0: float, y0: float, x1: float, y1: float, *, dense: int = 1
) -> _Coords:
    """A rectangle with up to *dense* vertices per side, in a random direction and start."""
    pts: _Coords = []
    corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]
    for (ax, ay), (bx, by) in pairwise(corners):
        k = rng.randint(1, dense)
        pts += [(ax + (bx - ax) * i / k, ay + (by - ay) * i / k) for i in range(k)]
    if rng.random() < 0.5:
        pts.reverse()
    s = rng.randrange(len(pts))
    return _close(pts[s:] + pts[:s])


def _split(rng: random.Random, ring: _Coords) -> list[_Coords]:
    """*ring* as one closed way, or as open ways cut at random vertices in random directions."""
    if rng.random() < 0.5:
        return [ring]
    n = len(ring) - 1
    cuts = sorted(rng.sample(range(n), min(n, rng.randint(1, 4))))
    pts = ring[cuts[0] : -1] + ring[: cuts[0] + 1]
    cuts = [c - cuts[0] for c in cuts] + [n]
    ways = [pts[a : b + 1] for a, b in pairwise(cuts) if b > a]
    return [w[::-1] if rng.random() < 0.5 else w for w in ways]


def _grid(rng: random.Random) -> tuple[list[_Coords], list[_Coords]]:
    """One or two shells, apart or sharing an edge, with holes that may share edges."""
    outers: list[_Coords] = []
    inners: list[_Coords] = []
    boxes: list[tuple[float, float, float, float]] = []
    x1 = 0
    for s in range(rng.randint(1, 2)):
        x0 = 0 if s == 0 else 20 if rng.random() < 0.5 else x1
        x1, y1 = x0 + rng.randint(2, 8), rng.randint(2, 8)
        outers.append(_rect(rng, x0, 0, x1, y1, dense=3))
        for _ in range(rng.randint(0, 8)):
            hx0, hy0 = rng.randint(2 * x0, 2 * x1 - 1) / 2, rng.randint(0, 2 * y1 - 1) / 2
            hx1, hy1 = (
                rng.randint(int(2 * hx0) + 1, 2 * x1) / 2,
                rng.randint(int(2 * hy0) + 1, 2 * y1) / 2,
            )
            if (hx0, hy0, hx1, hy1) == (x0, 0, x1, y1) or any(
                hx0 < b[2] and b[0] < hx1 and hy0 < b[3] and b[1] < hy1 for b in boxes
            ):
                continue
            boxes.append((hx0, hy0, hx1, hy1))
            inners.append(_rect(rng, hx0, hy0, hx1, hy1, dense=3))
        if boxes and rng.random() < 0.3:  # an island in a hole
            b = boxes[-1]
            if b[2] - b[0] > 0.5 and b[3] - b[1] > 0.5:
                outers.append(_rect(rng, b[0] + 0.25, b[1] + 0.25, b[2] - 0.25, b[3] - 0.25))
    scale, dx, dy = (rng.choice([1, 0.5, 1e-3, 0.1]), rng.uniform(-150, 150), rng.uniform(-60, 60))
    if rng.random() < 0.5:
        scale, dx, dy = 1, 0, 0
    move = lambda r: [(x * scale + dx, y * scale + dy) for x, y in r]  # noqa: E731
    return [move(r) for r in outers], [move(r) for r in inners]


def _diagonal(rng: random.Random) -> tuple[list[_Coords], list[_Coords]]:
    """A triangle and a hole along a stretch of its sloping edge, through computed points."""
    ax, ay, d = rng.uniform(-150, 150), rng.uniform(-60, 60), rng.choice([1e-3, 0.05, 1.0])
    bx, by = ax + rng.uniform(0.2, 1) * d, ay + rng.uniform(0.2, 1) * d
    cx, cy = ax + rng.uniform(0.2, 1) * d, ay - rng.uniform(0.0, 1) * d
    t1, t2 = sorted(rng.uniform(0.1, 0.9) for _ in range(2))
    q1, q2 = (ax + t1 * (bx - ax), ay + t1 * (by - ay)), (ax + t2 * (bx - ax), ay + t2 * (by - ay))
    mx, my = (q1[0] + q2[0]) / 2, (q1[1] + q2[1]) / 2
    inside = (mx + (cx - mx) * 0.3, my + (cy - my) * 0.3)
    return [_close([(ax, ay), (bx, by), (cx, cy)])], [_close([q1, q2, inside])]


def _star(rng: random.Random) -> tuple[list[_Coords], list[_Coords]]:
    """A star-shaped shell with small square holes inside it."""
    cx, cy, r = rng.uniform(-150, 150), rng.uniform(-60, 60), rng.choice([1e-3, 1.0])
    angles = sorted(rng.uniform(0, 2 * math.pi) for _ in range(rng.randint(3, 30)))
    shell = _close(
        [
            (cx + r * rng.uniform(0.5, 1) * math.cos(a), cy + r * rng.uniform(0.5, 1) * math.sin(a))
            for a in angles
        ]
    )
    inners: list[_Coords] = []
    for _ in range(rng.randint(0, 3)):
        hx, hy = cx + rng.uniform(-0.3, 0.3) * r, cy + rng.uniform(-0.3, 0.3) * r
        hole = _box(hx, hy, hx + rng.uniform(0.01, 0.2) * r, hy + rng.uniform(0.01, 0.2) * r)
        if Polygon(shell).contains(Polygon(hole)) and not any(
            Polygon(h).intersects(Polygon(hole)) for h in inners
        ):
            inners.append(hole)
    return [shell], inners


@pytest.mark.parametrize("seed", range(6))
def test_random_relations_match_the_reference(seed):
    rng = random.Random(seed)
    for _ in range(100):
        kind = rng.random()
        outers, inners = _grid(rng) if kind < 0.6 else _diagonal(rng) if kind < 0.8 else _star(rng)
        members = [("outer", w) for r in outers for w in _split(rng, r)]
        members += [("inner", w) for r in inners for w in _split(rng, r)]
        rng.shuffle(members)
        relation = _relation(members)
        _check(relation, _reference(relation))


@pytest.mark.parametrize("seed", range(3))
def test_hole_inscribed_in_its_shell_splits_it_at_each_contact(seed):
    """A hole whose vertices lie on its shell's edges splits it into pieces.

    The shell's grid coordinates are multiples of 10, so a tenth of each edge is a grid
    point.  The reference is exact: shapely's own difference drops slivers along the edges.
    """
    rng = random.Random(seed)
    tested = 0
    while tested < 100:
        n, r = rng.randint(3, 12), rng.choice([1e-4, 1e-2, 1.0])
        cx, cy = rng.uniform(-170, 170), rng.uniform(-80, 80)
        angles = sorted(rng.uniform(0, 2 * math.pi) for _ in range(n))
        shell = [
            (10 * round((cx + r * math.cos(a)) * 1e6), 10 * round((cy + r * math.sin(a)) * 1e6))
            for a in angles
        ]
        shell = [*shell, *shell[:2]]
        if any(
            (b[0] - a[0]) * (c[1] - b[1]) <= (b[1] - a[1]) * (c[0] - b[0])
            for a, b, c in zip(shell, shell[1:], shell[2:], strict=False)
        ):
            continue  # rounding left the shell not strictly convex
        shell = shell[:-1]
        tested += 1
        picks = sorted(rng.sample(range(n), rng.randint(3, n)))
        hole = []
        for e in picks:
            (ax, ay), (bx, by) = shell[e], shell[e + 1]
            t = rng.choice([5, rng.randint(1, 9)])
            hole.append((ax + (bx - ax) // 10 * t, ay + (by - ay) // 10 * t))
        hole = _close(hole[::-1] if rng.random() < 0.5 else hole)
        degrees = [[(x / 1e7, y / 1e7) for x, y in ring] for ring in (shell, hole)]
        feature = _relation_to_feature(_relation([("outer", degrees[0]), ("inner", degrees[1])]))
        assert feature is not None
        geometry = feature["geometry"]
        assert geometry["type"] == "MultiPolygon"
        assert len(geometry["coordinates"]) == len(picks)
        got = _grid_shape(geometry)
        assert all(p.exterior.is_ccw and not p.interiors for p in got.geoms)
        assert got.is_valid, shapely.is_valid_reason(got)
        assert got.area == Polygon(shell).area - Polygon(hole).area


_NOTCHED = _close([(0, 0), (4, 0), (4, 6), (2.5, 6), (2.5, 2), (1.5, 2), (1.5, 6), (0, 6)])


def _notch_fill(other: _Coords, hole: _Coords) -> tuple[Any, Any]:
    """The fill of a shell, a second shell in its notch, and a hole crossing both, and its area."""
    feature = _relation_to_feature(
        _relation([("outer", _NOTCHED), ("outer", other), ("inner", hole)])
    )
    assert feature is not None
    expected = Polygon(_NOTCHED).union(Polygon(other)).difference(Polygon(hole))
    return shape(feature["geometry"]), expected


@pytest.mark.parametrize(
    ("other", "hole", "area"),
    [
        (_box(1.5, 2.1, 2, 5.9), _box(0.25, 3.6, 3.75, 5), 17.7),
        (_box(1.5, 2.4, 2, 4.8), _box(0.25, 3.4, 3.75, 3.9), 19.7),
    ],
)
def test_edges_on_one_line_cross_another_edge_at_one_point(other, hole, area):
    got, expected = _notch_fill(other, hole)
    assert got.is_valid, shapely.is_valid_reason(got)
    assert got.area == pytest.approx(area)
    assert got.symmetric_difference(expected).area <= 1e-9


def test_edges_on_one_line_cross_another_edge_at_one_point_in_a_sweep():
    rng = random.Random(123)
    for _ in range(5000):
        a, b = sorted(v / 10 for v in rng.sample(range(21, 60), 2))
        y, z = sorted(v / 10 for v in rng.sample(range(21, 60), 2))
        got, expected = _notch_fill(_box(1.5, a, 2, b), _box(0.25, y, 3.75, z))
        assert got.is_valid, shapely.is_valid_reason(got)
        assert got.area == pytest.approx(expected.area, abs=1e-9)


def _variants(members: list[tuple[str, _Coords]]) -> Iterator[list[tuple[str, _Coords]]]:
    """*members* in every order, each ring from every start vertex in both directions."""

    def turns(ring: _Coords) -> list[_Coords]:
        starts = [_close(ring[i:-1] + ring[:i]) for i in range(len(ring) - 1)]
        return starts + [r[::-1] for r in starts]

    for order in permutations(members):
        roles = [role for role, _ in order]
        for rings in product(*(turns(ring) for _, ring in order)):
            yield list(zip(roles, rings, strict=True))


_LOBES = _close([(0, 0), (10, 1), (10, 4), (3, 0.3), (0, -3)])
_THIN = _close([(0, 0), (-15, -14.9999999), (-15.0000001, -15)])
_SPIKE = _close([(11.2, 9.1), (41.1, 38.9999999), (42, 38), (43, 40), (41.1000001, 39)])
_KNIFE_EDGES = [
    # (name, outers, inners, area in square degrees, polygons)
    (
        "thin triangle at OSM precision",
        [_close([(100, 40), (100.025, 40.0249999), (100.0250001, 40.025)])],
        [],
        5e-15,
        1,
    ),
    (
        "nearly parallel edges",
        [
            _close(
                [
                    (-35.7090207, -17.1427604),
                    (43.501218, 62.0674782),
                    (43.5012181, 62.0674783),
                    (-35.7090206, -17.1427603),
                ]
            )
        ],
        [],
        1e-14,
        1,
    ),
    (
        "nearly parallel edges whose lines meet outside",
        [_close([(-7, -14), (4, -3.0000001), (4.0000001, -3), (-6.9999999, -13.9999999)])],
        [],
        1e-14,
        1,
    ),
    ("vertex on its own ring's edge", [_LOBES], [], 15, 2),
    (
        "vertex on its own edge and a second shell",
        [_LOBES, _close([(3, 0.3), (0, 2), (0, 1)])],
        [],
        16.5,
        3,
    ),
    ("thin triangle touching a square", [_THIN, _square(0, 1)], [], 1 + 5e-15, 2),
    (
        "edges at nearly one angle at a shared vertex",
        [_box(10.2, 8.1, 11.2, 9.1), _SPIKE],
        [],
        2.399999995,
        2,
    ),
    (
        "decimal vertex on a steep edge",
        [_close([(0, 0), (1, 9), (1, 13), (0.9, 8.1), (0, 4)])],
        [],
        2,
        2,
    ),
    (
        "self-touching shell and a shell at its contact",
        [
            _close([(0, 0), (10, 1), (10, 4), (4, 0.4), (0, -1)]),
            _close([(4, 0.4), (0, -3), (0, -2)]),
        ],
        [],
        13,
        3,
    ),
    (
        "inner vertex on the outer at the origin",
        [_close([(-0.1, -0.3), (0.4, 1.2), (0.4, -1.5)])],
        [_close([(0, 0), (0.08, -0.2), (0.04, -0.4)])],
        0.663,
        1,
    ),
]


@pytest.mark.parametrize(
    ("outers", "inners", "area", "parts"),
    [c[1:] for c in _KNIFE_EDGES],
    ids=[c[0] for c in _KNIFE_EDGES],
)
def test_knife_edge_in_every_order_start_and_direction(outers, inners, area, parts):
    """Thin rings far from the origin, where only integer sums give their exact area."""
    members = [("outer", r) for r in outers] + [("inner", r) for r in inners]
    for variant in _variants(members):
        relation = _relation(variant)
        polygons = shapely.get_parts(_check(relation, _reference(relation)))
        assert len(polygons) == parts
        twice = 0
        for polygon in polygons:
            for i, ring in enumerate([polygon.exterior, *polygon.interiors]):
                pts = [(int(x), int(y)) for x, y in ring.coords]
                cross = sum(x0 * y1 - x1 * y0 for (x0, y0), (x1, y1) in pairwise(pts))
                twice += abs(cross) if i == 0 else -abs(cross)
        assert twice / 2 / _UNITS == pytest.approx(area, rel=1e-9)


def _same_fill(variants: list[list[tuple[str, _Coords]]]) -> Any:
    """The one fill that every variant of a relation gives, checked against the reference."""
    fills = [_check(relation, _reference(relation)) for relation in map(_relation, variants)]
    assert all(f.equals(fills[0]) for f in fills)
    return fills[0]


def test_fill_does_not_depend_on_how_inner_ways_stitch():
    """Open inner ways pair into rings three ways, in every member order (D-03)."""
    outers = [
        _close([(0, 0), (5, 5), (10, 0), (5, 2)]),
        _close([(0, 0), (5, -5), (10, 0), (5, -2)]),
    ]
    paths = [[(0, 0), (5, y), (10, 0)] for y in (4, 3, -3, -4)]
    shells = [("outer", r) for r in outers]
    variants = [shells + [("inner", w) for w in order] for order in permutations(paths)]
    for pairs in [((0, 1), (2, 3)), ((0, 2), (1, 3)), ((0, 3), (1, 2))]:
        rings = [paths[a] + paths[b][::-1][1:] for a, b in pairs]
        variants.append(shells + [("inner", r) for r in rings])
    assert _same_fill(variants).area == 20 * _UNITS


def test_fill_does_not_depend_on_how_outer_ways_stitch():
    """Two copies of each half of a square cancel, however they pair into rings (D-03)."""
    halves = [[(0, 0), (4, 0), (4, 4)], [(0, 0), (0, 4), (4, 4)]] * 2
    island = [("inner", _square(1, 3))]
    variants = [[("outer", w) for w in order] + island for order in permutations(halves)]
    for a, b in [(0, 1), (0, 2)]:
        rings = [halves[a] + halves[b][::-1][1:]] * 2
        variants.append([("outer", r) for r in rings] + island)
    assert _same_fill(variants).is_empty
    # Three darts around a gap, as darts or as two cycles through their tips, and a hole in it.
    a, b, c = (0, 0), (8, 0), (4, 6)
    tips = [[a, (4, -4), b, (4, -1)], [b, (10, 5), c, (5, 2)], [c, (-2, 5), a, (3, 2)]]
    gap = [("inner", _close([(4, -1), (5, 2), (3, 2)]))]
    darts = [[("outer", _close(t)) for t in tips] + gap]
    cycles = [
        _close([p for t in tips for p in t[:2]]),
        _close([p for t in tips[::-1] for p in t[2:]]),
    ]
    darts.append([("outer", r) for r in cycles] + gap)
    assert _same_fill(darts).area == 54 * _UNITS


@pytest.mark.parametrize(
    "outers",
    [
        [
            _close([(0, i / 1e4), (1, 1 + i / 1e4), (1, 1 + (i + 0.5) / 1e4), (0, (i + 0.5) / 1e4)])
            for i in range(20)
        ],
        [_close([(0, 0), (1, i / 16), (1, (i + 0.5) / 16)]) for i in range(16)],
        [_square(0, 1)] * 7,
    ],
    ids=["diagonal strips", "triangles sharing a vertex", "identical squares"],
)
def test_outers_with_overlapping_boxes_match_the_reference(outers):
    relation = _relation([("outer", r) for r in outers])
    _check(relation, _reference(relation))


@pytest.mark.parametrize(
    "ring",
    [
        [(0, 1), (2, 0), (0, 2), (3, 0)],
        [(1, 0), (0, 3), (1, 1), (0, 2)],
        [(1, 3), (3, 1), (0, 3), (3, 2)],
    ],
)
def test_crossing_rounded_onto_the_grid_moves_the_edges_near_it(ring):
    """A crossing rounds to a grid point beyond a third edge, which must pass through it too."""
    grid = _close([(10 + x / 1e7, 20 + y / 1e7) for x, y in ring])
    for variant in _variants([("outer", grid)]):
        relation = _relation(variant)
        _check(relation, _reference(relation))


@pytest.mark.parametrize(
    "outers",
    [
        # Two squares overlapping at an off-grid crossing, and a bow-tie, far larger than the
        # snapping slack, so a lost or wrong fill cannot pass.
        [[(0, 0), (6, 0), (6, 6), (0, 6)], [(3, 3.0000000333), (9, 3), (9, 9), (3, 9)]],
        [[(0, 0), (8, 8.0000000333), (8, 0), (0, 8)]],
    ],
)
def test_crossing_fill_far_above_the_slack_matches_the_reference(outers):
    relation = _relation([("outer", _close(r)) for r in outers])
    got = _check(relation, _reference(relation))
    assert got.area > 100 * _snap_slack(relation)


def test_empty_role_is_an_outer_in_the_oracle():
    relation = _relation([("", _close([(0, 0), (1, 0), (1, 1), (0, 1)]))])
    _check(relation, _reference(relation))


@pytest.mark.parametrize("seed", range(3))
def test_random_crossing_rings_on_a_fine_grid_match_the_reference(seed):
    rng = random.Random(seed)
    for _ in range(300):
        size = rng.choice([4, 8, 30])
        members = [
            (
                "outer" if i == 0 else rng.choice(["outer", "inner"]),
                _close(
                    [
                        (10 + rng.randint(0, size) / 1e7, 20 + rng.randint(0, size) / 1e7)
                        for _ in range(rng.randint(3, 7))
                    ]
                ),
            )
            for i in range(rng.randint(1, 3))
        ]
        relation = _relation(members)
        _check(relation, _reference(relation))


def test_edges_on_one_decimal_line_cross_another_edge_at_one_point():
    def shear(ring: _Coords) -> _Coords:
        return [(round(x + 0.1 * y, 7), y) for x, y in ring]

    other, hole = _box(1.5, 2.1, 2, 5.9), _box(0.25, 3.6, 3.75, 5)
    relation = _relation(
        [("outer", shear(_NOTCHED)), ("outer", shear(other)), ("inner", shear(hole))]
    )
    _check(relation, _reference(relation))


def test_duplicate_member_ways_cancel_in_every_member_order():
    """Ways given twice add nothing, however they would pair with each other."""
    p, u, v, w = (0, 0), (1, 2), (2, 1), (-1, 2)
    outer = ("outer", _close([(0, -1), (4, -1), (4, 4), (0, 4)]))
    inners = [("inner", [p, u, v, p]), *[("inner", [p, u])] * 2, *[("inner", [p, w, u])] * 2]
    areas = set()
    for order in permutations(inners):
        feature = _relation_to_feature(_relation([outer, *order]))
        assert feature is not None
        got = shape(feature["geometry"])
        assert got.is_valid
        areas.add(round(got.area, 9))
    assert areas == {18.5}


# ---------------------------------------------------------------------------
# Edges on no ring
# ---------------------------------------------------------------------------


def _stitch_variants(members: list[tuple[str, _Coords]]) -> Iterator[list[tuple[str, _Coords]]]:
    """*members* in every order, reversed in every combination, split at a vertex, or joined."""
    yield from (list(order) for order in permutations(members))
    for mask in range(1, 1 << len(members)):
        yield [(r, w[::-1] if mask >> i & 1 else w) for i, (r, w) in enumerate(members)]
    for i, (role, way) in enumerate(members):
        for j in range(1, len(way) - 1):
            yield [*members[:i], (role, way[: j + 1]), (role, way[j:]), *members[i + 1 :]]
    for i, ((r, a), (s, b)) in enumerate(pairwise(members)):
        if r == s and a[-1] == b[0]:
            yield [*members[:i], (r, a + b[1:]), *members[i + 2 :]]


_HALVES = [("outer", [(0, 0), (4, 0), (4, 4)]), ("outer", [(4, 4), (0, 4), (0, 0)])]
# Each case is a name, the members, and the area they fill.
_STRAYS = [
    (
        "ring with a spur",
        [
            ("outer", [(0, 0), (2, 0), (4, 0)]),
            ("outer", [(4, 0), (4, 4)]),
            ("outer", [(4, 4), (0, 4)]),
            ("outer", [(0, 4), (0, 2), (0, 0)]),
            ("outer", [(0, 0), (-2, -2)]),
        ],
        16,
    ),
    (
        "subdivided spur",
        [*_HALVES, ("outer", [(4, 4), (5, 5)]), ("outer", [(5, 5), (6, 5), (7, 7)])],
        16,
    ),
    (
        "several spurs, one inside",
        [
            *_HALVES,
            ("outer", [(0, 0), (-1, 0)]),
            ("outer", [(4, 0), (5, -1)]),
            ("outer", [(4, 4), (4, 6)]),
            ("outer", [(0, 4), (1, 3)]),
        ],
        16,
    ),
    (
        "branched spur tree",
        [
            *_HALVES,
            ("outer", [(4, 4), (6, 6)]),
            ("outer", [(6, 6), (8, 6), (9, 7)]),
            ("outer", [(6, 6), (6, 8)]),
            ("outer", [(8, 6), (9, 5)]),
        ],
        16,
    ),
    (
        "two rings joined by a stray path",
        [
            *_HALVES,
            ("outer", [(4, 4), (6, 5), (8, 4)]),
            ("outer", [(8, 0), (12, 0), (12, 4)]),
            ("outer", [(12, 4), (8, 4), (8, 0)]),
        ],
        32,
    ),
    (
        "open way holding a loop and a tail",
        [("outer", [(-2, -2), (0, 0), (4, 0), (4, 4), (0, 4), (0, 0)])],
        16,
    ),
    (
        "spur off a hole",
        [
            ("outer", _square(-2, 6)),
            ("inner", [(0, 0), (4, 0), (4, 4)]),
            ("inner", [(4, 4), (0, 4), (0, 0)]),
            ("inner", [(4, 4), (5, 5)]),
        ],
        48,
    ),
]


@pytest.mark.parametrize(("members", "area"), [c[1:] for c in _STRAYS], ids=[c[0] for c in _STRAYS])
def test_edges_on_no_ring_drop_in_every_variant(members, area):
    """A spur, a stray path, or a tail drops; the rings it touches stay, in every variant."""
    first = _relation_to_feature(_relation(members))
    assert first is not None
    got = shape(first["geometry"])
    assert got.is_valid
    assert got.area == area
    for variant in _stitch_variants(members):
        assert _relation_to_feature(_relation(variant)) == first


def test_inner_rings_sharing_a_way_given_once_keep_one_outline():
    """Three paths join two junctions, and every variant keeps the same two as a hole.

    The walk starts at (2, 1), the lower junction, on the first path counterclockwise from
    the angle -pi: the right square's bottom.  Heading west at (2, 2), it takes the sharpest
    left turn, down the shared way, so the right square is the hole, and the left square's
    other three sides drop.
    """
    left, shared, right = (
        [(2, 1), (1, 1), (1, 2), (2, 2)],
        [(2, 1), (2, 2)],
        [(2, 1), (3, 1), (3, 2), (2, 2)],
    )
    members = [("outer", _square(0, 6)), ("inner", left), ("inner", shared), ("inner", right)]
    first = _relation_to_feature(_relation(members))
    assert first is not None
    assert shape(first["geometry"]).equals(Polygon(_square(0, 6), [_box(2, 1, 3, 2)]))
    variants = list(_stitch_variants(members))
    # The left square closed with the right sides open, and the outline of both closed.
    variants.append([members[0], ("inner", [*shared, *left[-2::-1]]), ("inner", right)])
    variants.append([members[0], ("inner", [*right, *left[-2::-1]]), ("inner", shared)])
    for variant in variants:
        assert _relation_to_feature(_relation(variant)) == first


@pytest.mark.parametrize(
    "members",
    [
        [("outer", _square(0, 4)), ("outer", _box(4, 4, 8, 8))],
        [("outer", _square(0, 6)), ("inner", _U_HOLE), ("inner", _box(1, 4, 5, 5))],
        [("outer", _square(0, 10)), ("outer", _square(2, 8)), ("inner", _square(1, 9))],
    ],
    ids=["shells touching at a vertex", "U hole and cap", "nested rings"],
)
def test_valid_relation_output_does_not_depend_on_its_ways(members):
    first = _relation_to_feature(_relation(members))
    for variant in _stitch_variants(members):
        assert _relation_to_feature(_relation(variant)) == first


def test_doubled_spur_edge_drops_with_the_spur():
    """A doubled edge lies on no bridge, but alone it bounds nothing."""
    spur = [("outer", [(0, 0), (-2, -2), (-3, -2)]), ("outer", [(-3, -2), (-2, -2)])]
    for variant in _stitch_variants([*_HALVES, *spur]):
        feature = _relation_to_feature(_relation(variant))
        assert feature is not None
        assert shape(feature["geometry"]).area == 16


def test_spur_given_twice_cancels_and_once_drops():
    spur = ("outer", [(0, 0), (-2, -2)])
    for members in ([*_HALVES, spur, spur], [*_HALVES, spur, spur, spur]):
        feature = _relation_to_feature(_relation(members))
        assert feature is not None
        assert shape(feature["geometry"]).area == 16


@pytest.mark.parametrize(
    "way",
    [
        # A repeated vertex, a point that snaps onto its neighbor, and a spur that snaps away.
        [(0, 0), (4, 0), (4, 0), (4, 4), (0, 4), (0, 0)],
        [(0, 0), (4, 0), (4.00000001, 0), (4, 4), (0, 4), (0, 0)],
        [(0.00000001, 0.00000001), (0, 0), (4, 0), (4, 4), (0, 4), (0, 0)],
    ],
)
def test_repeated_and_snapped_points_add_no_edge(way):
    for variant in _stitch_variants([("outer", way)]):
        feature = _relation_to_feature(_relation(variant))
        assert feature is not None
        assert shape(feature["geometry"]).area == 16


# ---------------------------------------------------------------------------
# Edges that overlap or repeat cancel by parity before stitching
# ---------------------------------------------------------------------------


def _orders_and_directions(members: list[tuple[str, _Coords]]) -> list[list[tuple[str, _Coords]]]:
    """*members* in every order, each way forward or reversed."""
    return [
        [(role, way[::-1] if mask >> i & 1 else way) for i, (role, way) in enumerate(order)]
        for order in permutations(members)
        for mask in range(1 << len(order))
    ]


def _one_output(variants: list[list[tuple[str, _Coords]]], area: float) -> None:
    """Every variant gives the first one's output, which matches the reference and *area*."""
    first = _relation_to_feature(_relation(variants[0]))
    assert first is not None
    assert shape(first["geometry"]).area == pytest.approx(area)
    for variant in variants:
        relation = _relation(variant)
        assert _relation_to_feature(relation) == first
        _check(relation, _reference(relation))


def _grid_ways(members: list[tuple[str, _Coords]], role: str) -> list[_Grid]:
    return [[(round(x * 1e7), round(y * 1e7)) for x, y in way] for r, way in members if r == role]


def _ring_edges(rings: list[_Grid]) -> set[tuple[tuple[int, int], tuple[int, int]]]:
    return {(min(p, q), max(p, q)) for ring in rings for p, q in pairwise(ring)}


def _odd_edges_without_bridges(ways: list[_Grid]) -> set[tuple[tuple[int, int], tuple[int, int]]]:
    """The edges of *ways* cut at every vertex inside them, kept when given an odd number of
    times, without the edges whose ends fall apart when they go."""
    points = {p for way in ways for p in way}
    count: dict[tuple[tuple[int, int], tuple[int, int]], int] = {}
    for way in ways:
        for a, b in pairwise(way):
            line = LineString([a, b])
            inside = [p for p in points if p not in (a, b) and line.intersects(Point(p))]
            cut = [a, *sorted(inside, key=lambda p: Point(a).distance(Point(p))), b]
            for p, q in pairwise(cut):
                edge = (min(p, q), max(p, q))
                count[edge] = count.get(edge, 0) + 1
    odd = {edge for edge, k in count.items() if k % 2}

    def joined(edges: set[Any], a: Any, b: Any) -> bool:
        seen, todo = {a}, [a]
        while todo:
            p = todo.pop()
            for q in {v for e in edges if p in e for v in e} - seen:
                seen.add(q)
                todo.append(q)
        return b in seen

    return {e for e in odd if joined(odd - {e}, *e)}


_ON_ONE_RAY = [
    ("outer", [(0, 0), (1, 0), (1, 2), (3, 2), (4, 0)]),
    ("outer", [(0, 0), (2, 0), (4, 0)]),
    ("outer", [(0, 0), (0, 4), (4, 4), (4, 0)]),
]


def test_paths_leaving_a_vertex_on_one_ray_give_one_fill():
    """Two paths leave (0, 0) eastward; their shared stretch cancels before any walk."""
    (_, p), (_, q), r = _ON_ONE_RAY
    closed = p + q[::-1][1:]
    variants = _orders_and_directions(_ON_ONE_RAY)
    variants += [[("outer", closed), r], [("outer", closed[::-1]), r]]
    _one_output(variants, 5)
    outers, _ = _relation_rings(_relation(_ON_ONE_RAY))
    assert _ring_edges(outers) == _odd_edges_without_bridges(_grid_ways(_ON_ONE_RAY, "outer"))


def test_doubled_path_fills_alike_however_its_ways_split():
    a, b, c = (2, 0), (2, 2), (0, 0)
    sides = [("outer", [a, c, (0, 2), b]), ("outer", [a, b]), ("outer", [a, (5, 0), (5, 2), b])]
    spur = [c, (-1, 0), (-2, 0)]
    whole = [*sides, ("outer", spur), ("outer", spur)]
    split = [*sides, ("outer", spur), ("outer", spur[:2]), ("outer", spur[1:])]
    _one_output([whole, *_stitch_variants(split)], 6)


@pytest.mark.parametrize(
    "spur", [[(0, 0), (-1, 0), (0, 0)], [(0, 0), (-1, 0), (-2, 0), (-1, 0), (0, 0)]]
)
def test_way_out_and_back_cancels_like_two_copies(spur):
    """A way that runs out and back fills as two ways with its halves do."""
    a, b, c = (2, 0), (2, 2), (0, 0)
    sides = [("outer", [a, c, (0, 2), b]), ("outer", [a, b]), ("outer", [a, (5, 0), (5, 2), b])]
    members = [*sides, ("outer", spur)]
    half = len(spur) // 2
    copies = [*sides, ("outer", spur[: half + 1]), ("outer", spur[half:])]
    _one_output([*_stitch_variants(members), copies], 6)


def _straight_run(ring: _Coords, k: int) -> _Coords:
    """The longest stretch of *ring* from vertex *k* along one axis."""
    for axis in (0, 1):
        m = k
        while m + 1 < len(ring) and ring[m + 1][axis] == ring[k][axis]:
            m += 1
        if m > k:
            return ring[k : m + 1]
    return ring[k : k + 2]


def _assert_angles_are_distinct(relation: dict[str, Any]) -> None:
    """No two paths leave a junction on one ray once the ways are noded."""
    outer_ways, inner_ways = _relation_ways(relation)
    noded = _node([*outer_ways, *inner_ways], len(outer_ways))[0]
    for ways in (noded[: len(outer_ways)], noded[len(outer_ways) :]):
        paths, _ = _paths(ways)
        for p, ends in _Walks(paths).at.items():
            key = _angle_key(p)
            firsts = [paths[e >> 1][1] if e % 2 == 0 else paths[e >> 1][-2] for e in ends]
            assert all(key(a) < key(b) for a, b in pairwise(firsts))


@pytest.mark.parametrize("seed", range(4))
def test_doubled_paths_and_spurs_fill_alike_in_every_split(seed):
    """Random rings, with stretches given twice, once whole and once at the ring's vertices."""
    rng = random.Random(seed)
    for _ in range(25):
        outers, inners = _grid(rng)
        rings = [("outer", r) for r in outers] + [("inner", r) for r in inners]
        straight: list[tuple[str, _Coords]] = []
        detailed: list[tuple[str, _Coords]] = []
        for role, ring in rings:
            if rng.random() < 0.5:
                run = _straight_run(ring, rng.randrange(len(ring) - 1))
                straight += [(role, [run[0], run[-1]])] * 2
                detailed += [(role, [run[0], run[-1]]), (role, run[::-1])]
            if rng.random() < 0.3:
                x, y = ring[rng.randrange(len(ring) - 1)]
                spur = (role, [(x, y), (x + 0.3125, y - 0.6875)])
                straight.append(spur)
                detailed.append(spur)
        first = [(role, w) for role, ring in rings for w in _split(rng, ring)] + straight
        second = [(role, w) for role, ring in rings for w in _split(rng, ring)] + detailed
        second = [(role, w[::-1] if rng.random() < 0.5 else w) for role, w in second]
        rng.shuffle(second)
        relation = _relation(first)
        _check(relation, _reference(relation))
        assert _relation_to_feature(_relation(second)) == _relation_to_feature(relation)
        _assert_angles_are_distinct(relation)


@pytest.mark.parametrize("bend", [(7, 3), (5, 3)], ids=["bend out", "bend in"])
def test_inner_vertex_on_a_cancelled_outer_path_drops_the_inner(bend):
    """Two outer ways share the path through *bend*, which cancels, so *bend* lies outside."""
    outer = [(0, 0), (6, 0), (6, 1), bend, (6, 5), (6, 6), (0, 6), (0, 0)]
    notch = [(6, 1), bend, (6, 5), (3, 5), (3, 4), (3, 2), (3, 1), (6, 1)]
    inner = ("inner", [bend, (3, 2), (2, 2), (2, 4), (3, 4), bend])
    members = [("outer", outer), ("outer", notch), inner]
    shared = ("outer", [(6, 1), bend, (6, 5)])
    exposed = [("outer", outer[4:] + outer[1:3]), shared, ("outer", notch[2:]), shared, inner]
    _one_output([*_orders_and_directions(members), exposed], 24)


@pytest.mark.parametrize("copies", [1, 2])
def test_open_outer_path_holds_no_inner(copies):
    """An open outer path outside the shell is dropped, so the inner on it lies outside."""
    shell = ("outer", _square(0, 4))
    stray = ("outer", [(-1, -2), (-1, 6), (5, 6), (5, -2)])
    inner = ("inner", _square(-1, 5))
    _one_output([[shell, *[stray] * copies, inner], [shell, inner]], 16)


_DEEP_NOTCH = [(0, 0), (6, 0), (6, 6), (4, 6), (4, 2), (2, 2), (2, 6), (0, 6), (0, 0)]
_ACROSS_NOTCH = [(1, 1), (5, 1), (5, 4), (1, 4), (1, 1)]


@pytest.mark.parametrize(
    "extra",
    [
        [],
        [[(1, 4), (5, 4)]] * 2,
        [[(1, 4), (3, 4), (5, 4)]] * 2,
        [[(1, 4), (5, 4)], [(1, 4), (3, 4), (5, 4)]],
    ],
    ids=["alone", "short twice", "dense twice", "short and dense"],
)
def test_vertex_inside_a_straight_inner_edge_holds_nothing_back(extra):
    """A vertex at (3, 4), inside a straight inner edge and outside the cover, drops no inner."""
    members = [("outer", _DEEP_NOTCH), ("inner", _ACROSS_NOTCH), *[("inner", w) for w in extra]]
    _one_output(list(_stitch_variants(members)), 20)
    _one_output(
        [[("outer", _DEEP_NOTCH), ("inner", [*_ACROSS_NOTCH[:3], (3, 4), *_ACROSS_NOTCH[3:]])]], 20
    )


@pytest.mark.parametrize("x", [2.5, 3, 3.5, 3.75])
def test_inner_crossing_is_a_corner_with_or_without_a_vertex(x):
    """The hole crosses a ring in the notch at (3, 4) and (3.5, 4); a doubled path puts (x, 4)."""
    path = ("inner", [(1, 4), (x, 4), (5, 4)])
    crossed = [("outer", _DEEP_NOTCH), ("inner", _ACROSS_NOTCH), ("inner", _box(3, 3, 3.5, 5))]
    _one_output([[*crossed, path, path], crossed], 28)


@pytest.mark.parametrize("dense", [False, True])
def test_outer_crossing_joins_a_block_with_or_without_a_vertex(dense):
    """Outer squares cross at (4, 2) and (2, 4), so the inner ring in their overlap lies outside."""
    squares = [("outer", _square(0, 4)), ("outer", _square(2, 6)), ("inner", _square(2.5, 3.5))]
    via = [[(4, 2)], [(2, 4)]] if dense else [[], []]
    paths = [("outer", [(4, 0), *via[0], (4, 4)]), ("outer", [(0, 4), *via[1], (4, 4)])]
    _one_output([[*squares, *paths, *paths], squares], 24)


def test_inner_crossing_on_the_outer_ring_holds_with_or_without_a_vertex():
    """The inner rings cross at (2, 4), on the notch's edge, which a doubled path makes a vertex."""
    rings = [("outer", _DEEP_NOTCH), ("inner", _ACROSS_NOTCH), ("inner", _box(1.5, 3, 2, 5))]
    path = ("inner", [(1, 4), (2, 4), (5, 4)])
    _one_output([rings, [*rings, path, path]], 20)
