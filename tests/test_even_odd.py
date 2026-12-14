"""Multipolygon assembly checked against a shapely reference of the even-odd rule.

shapely is a test-only dependency: ``tiny_osm`` never imports it (D-03, D-10).
"""

from __future__ import annotations

import math
import random
from itertools import islice, pairwise, permutations
from typing import Any

import pytest
import shapely
from shapely.geometry import LinearRing, MultiPolygon, Point, Polygon, shape

from tiny_osm._geojson import _assemble_rings, _coords_from_geometry, _relation_to_feature

_Coords = list[tuple[float, float]]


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
# The reference: even-odd fill of the outers and the held inners, clipped to the outers
# ---------------------------------------------------------------------------


def _rings_by_role(
    relation: dict[str, Any],
) -> tuple[list[Polygon], list[tuple[Polygon, list[list[float]]]]]:
    """The outer areas, and the inner areas with their rings."""
    ways: dict[str, list[list[list[float]]]] = {"outer": [], "inner": []}
    for member in relation["members"]:
        ways[member["role"] or "outer"].append(_coords_from_geometry(member["geometry"]))
    rings = {role: _assemble_rings(role_ways) for role, role_ways in ways.items()}
    outers = [shapely.make_valid(Polygon(r)) for r in rings["outer"]]
    inners = [(shapely.make_valid(Polygon(r)), r) for r in rings["inner"]]
    return [p for p in outers if not p.is_empty], [(p, r) for p, r in inners if not p.is_empty]


def _holders(inners: list[list[list[float]]], outers: list[Polygon]) -> list[list[int]]:
    """For each inner ring, the outers that none of its vertices lies strictly outside.

    A vertex within the rounding distance of an outer's boundary counts as on it.  That
    distance scales with the vertex's coordinates plus the outer's extent, so it stays
    positive at the origin.
    """
    tree = shapely.STRtree(outers)
    scales = [max(map(abs, outer.bounds)) for outer in outers]
    return [
        [
            int(j)
            for j in tree.query(LinearRing(ring), predicate="intersects")
            if all(
                outers[int(j)].covers(Point(x, y))
                or outers[int(j)].boundary.distance(Point(x, y))
                <= (abs(x) + abs(y) + scales[int(j)]) * 2**-48
                for x, y in ring
            )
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
    outers, inners = _rings_by_role(relation)
    if not outers:
        return None
    holders = _holders([r for _, r in inners], outers)
    kept = [(p, h) for (p, _), h in zip(inners, holders, strict=True) if h]
    fill = None
    every = outers + [p for p, _ in kept]
    if all(p.geom_type == "Polygon" and not p.interiors for p in every) and all(
        len(h) == 1 for _, h in kept
    ):
        holes: list[list[Any]] = [[] for _ in outers]
        for p, h in kept:
            holes[h[0]].append(p.exterior)
        direct = MultiPolygon(
            [Polygon(o.exterior, hs) for o, hs in zip(outers, holes, strict=True)]
        )
        fill = direct if direct.is_valid else None
    if fill is None:
        fill = shapely.make_valid(shapely.intersection(_even_odd(every), shapely.union_all(outers)))
    parts = [
        q
        for part in shapely.get_parts(fill)
        for q in shapely.get_parts(part)
        if q.geom_type == "Polygon" and q.area > 0
    ]
    return MultiPolygon(parts) if parts else None


def _check(relation: dict[str, Any], expected: Any) -> None:
    feature = _relation_to_feature(relation)
    if expected is None:
        assert feature is None
        return
    assert feature is not None
    geometry = feature["geometry"]
    polygons = (
        [geometry["coordinates"]] if geometry["type"] == "Polygon" else geometry["coordinates"]
    )
    # RFC 7946: shells counterclockwise, holes clockwise.
    assert all(
        LinearRing(ring).is_ccw == (i == 0)
        for polygon in polygons
        for i, ring in enumerate(polygon)
    )
    got = shape(geometry)
    assert got.is_valid, shapely.is_valid_reason(got)
    assert got.symmetric_difference(expected).area <= 1e-9 * expected.area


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
        assert expected.area == pytest.approx(area)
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
    """A hole whose vertices are computed points on its shell's edges splits it into pieces.

    The reference is exact: shapely's own difference drops slivers along these edges.
    """
    rng = random.Random(seed)
    for _ in range(100):
        n, r = rng.randint(3, 12), rng.choice([1e-4, 1e-2, 1.0])
        cx, cy = rng.uniform(-170, 170), rng.uniform(-80, 80)
        angles = sorted(rng.uniform(0, 2 * math.pi) for _ in range(n))
        shell = _close([(cx + r * math.cos(a), cy + r * math.sin(a)) for a in angles])
        picks = sorted(rng.sample(range(n), rng.randint(3, n)))
        hole = []
        for e in picks:
            (ax, ay), (bx, by) = shell[e], shell[e + 1]
            t = rng.choice([0.5, rng.uniform(0.1, 0.9)])
            hole.append((ax + t * (bx - ax), ay + t * (by - ay)))
        hole = _close(hole[::-1] if rng.random() < 0.5 else hole)
        feature = _relation_to_feature(_relation([("outer", shell), ("inner", hole)]))
        assert feature is not None
        geometry = feature["geometry"]
        assert geometry["type"] == "MultiPolygon"
        assert len(geometry["coordinates"]) == len(picks)
        assert all(len(p) == 1 and LinearRing(p[0]).is_ccw for p in geometry["coordinates"])
        got = shape(geometry)
        assert got.is_valid, shapely.is_valid_reason(got)
        expected = Polygon(shell).area - Polygon(hole).area
        assert got.area == pytest.approx(expected, rel=1e-9)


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


def test_thin_triangle_at_osm_precision_keeps_its_area():
    triangle = _close([(100, 40), (100.025, 40.0249999), (100.0250001, 40.025)])
    feature = _relation_to_feature(_relation([("outer", triangle)]))
    assert feature is not None
    assert shape(feature["geometry"]).area == pytest.approx(Polygon(triangle).area, rel=1e-6)


@pytest.mark.parametrize(
    "ring",
    [
        [
            (-35.7090207, -17.1427604),
            (43.501218, 62.0674782),
            (43.5012181, 62.0674783),
            (-35.7090206, -17.1427603),
        ],
        [(-7, -14), (4, -3.0000001), (4.0000001, -3), (-6.9999999, -13.9999999)],
    ],
    ids=["parallel", "lines meet outside"],
)
def test_nearly_parallel_edges_that_never_cross_stay_whole(ring):
    feature = _relation_to_feature(_relation([("outer", _close(ring))]))
    assert feature is not None
    got = shape(feature["geometry"])
    assert got.is_valid, shapely.is_valid_reason(got)
    assert got.area == pytest.approx(Polygon(ring).area, rel=1e-6)


_LOBES = [(0, 0), (10, 1), (10, 4), (3, 0.3), (0, -3), (0, 0)]


@pytest.mark.parametrize("flip", [(False, False), (False, True), (True, False), (True, True)])
def test_shell_that_touches_itself_once_noded_keeps_both_lobes(flip):
    """A second shell puts the first one's vertex (3, 0.3) on its first edge, within ulps."""
    other = _close([(3, 0.3), (0, 2), (0, 1)])
    rings = [r[::-1] if f else r for r, f in zip((_LOBES, other), flip, strict=True)]
    relation = _relation([("outer", r) for r in rings])
    _check(relation, _reference(relation))
    assert _reference(relation).area == pytest.approx(16.5)


@pytest.mark.parametrize("reverse", [False, True])
def test_thin_triangle_touching_a_shell_keeps_its_area(reverse):
    """The triangle's edges at (0, 0) share a float angle; its signed area rounds to zero."""
    triangle = _close([(0, 0), (-15, -14.9999999), (-15.0000001, -15)])
    relation = _relation(
        [("outer", triangle[::-1] if reverse else triangle), ("outer", _square(0, 1))]
    )
    feature = _relation_to_feature(relation)
    assert feature is not None
    got = shape(feature["geometry"])
    assert got.is_valid, shapely.is_valid_reason(got)
    assert got.geom_type == "MultiPolygon"
    assert sorted(p.area for p in got.geoms) == pytest.approx([Polygon(triangle).area, 1])


@pytest.mark.parametrize("reverse", [False, True])
def test_inner_vertex_on_the_outer_at_the_origin_is_held(reverse):
    outer = _close([(-0.1, -0.3), (0.4, 1.2), (0.4, -1.5)])
    inner = _close([(0, 0), (0.08, -0.2), (0.04, -0.4)])
    relation = _relation([("outer", outer[::-1] if reverse else outer), ("inner", inner)])
    _check(relation, _reference(relation))


@pytest.mark.parametrize("reverse", [False, True])
def test_vertex_within_ulps_of_its_own_ring_splits_it(reverse):
    """(3, 0.3) lies just off the first edge, which the edge into it crosses within ulps."""
    relation = _relation([("outer", _LOBES[::-1] if reverse else _LOBES)])
    _check(relation, _reference(relation))


@pytest.mark.xfail(
    reason="edges on one decimal line lie on two binary lines and put two points on the "
    "edge they cross (D-03 limits)",
    strict=True,
)
def test_edges_on_one_decimal_line_cross_another_edge_at_one_point():
    def shear(ring: _Coords) -> _Coords:
        return [(round(x + 0.1 * y, 7), y) for x, y in ring]

    other, hole = _box(1.5, 2.1, 2, 5.9), _box(0.25, 3.6, 3.75, 5)
    relation = _relation(
        [("outer", shear(_NOTCHED)), ("outer", shear(other)), ("inner", shear(hole))]
    )
    _check(relation, _reference(relation))
