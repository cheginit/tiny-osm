"""Tests for tiny_osm._geojson - OSM element → GeoJSON Feature conversion."""

from __future__ import annotations

import random
import sys
import time
from itertools import pairwise, permutations
from typing import TYPE_CHECKING

import pytest

from tiny_osm._fill import _enclosing, _EvenOdd
from tiny_osm._geojson import (
    _is_area,
    _node_to_feature,
    _relation_to_feature,
    _signed_area,
    _way_to_feature,
    elements_to_features,
)
from tiny_osm._grid import _area2, _is_closed
from tiny_osm._index import _Chains
from tiny_osm._stitch import _assemble_rings

if TYPE_CHECKING:
    from collections.abc import Callable

# ---------------------------------------------------------------------------
# _is_area - the closed-way-is-area heuristic
# ---------------------------------------------------------------------------


class TestIsArea:
    def test_area_yes_is_polygon(self):
        assert _is_area({"highway": "pedestrian", "area": "yes"})

    def test_area_no_overrides_area_keys(self):
        # Explicit area=no wins even if `natural` or `landuse` is present
        assert not _is_area({"natural": "water", "area": "no"})

    def test_natural_water_is_polygon(self):
        assert _is_area({"natural": "water"})

    def test_natural_coastline_is_line(self):
        assert not _is_area({"natural": "coastline"})

    def test_waterway_river_is_line_even_when_closed(self):
        # Riverbanks drawn as closed ways are still lines unless tagged otherwise
        assert not _is_area({"waterway": "river"})

    def test_area_tag_beside_a_line_value_is_polygon(self):
        assert _is_area({"natural": "water", "waterway": "river"})
        assert _is_area({"building": "yes", "natural": "cliff"})

    def test_waterway_riverbank_is_polygon(self):
        # riverbank/dock/boatyard are area-valued `waterway` types
        assert _is_area({"waterway": "riverbank"})

    def test_building_is_polygon(self):
        assert _is_area({"building": "yes"})

    def test_landuse_basin_is_polygon(self):
        assert _is_area({"landuse": "basin"})

    def test_highway_residential_is_line(self):
        assert not _is_area({"highway": "residential"})

    def test_empty_tags_is_line(self):
        assert not _is_area({})

    @pytest.mark.parametrize(
        "tags",
        [
            {"shop": "mall"},
            {"tourism": "zoo"},
            {"office": "company"},
            {"historic": "castle"},
            {"public_transport": "platform"},
            {"aeroway": "apron"},
            {"highway": "rest_area"},
            {"man_made": "wastewater_plant"},
            {"waterway": "dam"},
        ],
    )
    def test_polygon_features_table_areas(self, tags):
        assert _is_area(tags)

    @pytest.mark.parametrize(
        "tags",
        [
            {"aeroway": "taxiway"},
            {"natural": "arete"},
            {"man_made": "pipeline"},
            {"waterway": "weir"},
            {"barrier": "fence"},
            {"shop": "mall", "area": "no"},
            {"highway": "residential", "shop": "no"},
            {"building": "no"},
        ],
    )
    def test_polygon_features_table_lines(self, tags):
        assert not _is_area(tags)


# ---------------------------------------------------------------------------
# _is_closed - ring closure detection
# ---------------------------------------------------------------------------


class TestIsClosed:
    def test_fewer_than_three_distinct_points_is_not_a_ring(self):
        assert not _is_closed([[0, 0], [1, 0], [1, 0], [0, 0]])

    def test_closed_square(self):
        assert _is_closed([[0, 0], [1, 0], [1, 1], [0, 0]])

    def test_open_line(self):
        assert not _is_closed([[0, 0], [1, 0], [2, 0]])

    def test_too_few_points(self):
        # Three points can't close into a valid ring
        assert not _is_closed([[0, 0], [1, 0], [0, 0]])


# ---------------------------------------------------------------------------
# _node_to_feature
# ---------------------------------------------------------------------------


class TestNodeToFeature:
    def test_untagged_node_is_dropped(self):
        node = {"type": "node", "id": 1, "lat": 30.25, "lon": -97.75}
        assert _node_to_feature(node) is None

    def test_tagged_node_becomes_point(self):
        node = {
            "type": "node",
            "id": 42,
            "lat": 30.25,
            "lon": -97.75,
            "tags": {"highway": "traffic_signals"},
        }
        feat = _node_to_feature(node)
        assert feat is not None
        assert feat["type"] == "Feature"
        assert feat["id"] == "node/42"
        assert feat["geometry"] == {"type": "Point", "coordinates": [-97.75, 30.25]}
        assert feat["properties"]["osm_type"] == "node"
        assert feat["properties"]["osm_id"] == 42
        assert feat["properties"]["highway"] == "traffic_signals"

    def test_osm_id_tag_does_not_replace_the_element_id(self):
        node = {
            "type": "node",
            "id": 42,
            "lat": 0,
            "lon": 0,
            "tags": {"osm_id": "7", "osm_type": "x"},
        }
        props = _node_to_feature(node)["properties"]  # pyright: ignore[reportOptionalSubscript]
        assert (props["osm_type"], props["osm_id"]) == ("node", 42)


# ---------------------------------------------------------------------------
# _way_to_feature
# ---------------------------------------------------------------------------


def _way(*pts: tuple[float, float], way_id: int = 1, tags: dict[str, str] | None = None) -> dict:
    return {
        "type": "way",
        "id": way_id,
        "tags": tags or {},
        "geometry": [{"lat": lat, "lon": lon} for lon, lat in pts],
    }


class TestWayToFeature:
    def test_open_way_becomes_linestring(self):
        w = _way((-97.75, 30.25), (-97.74, 30.26), tags={"highway": "residential"})
        feat = _way_to_feature(w)
        assert feat is not None
        assert feat["geometry"]["type"] == "LineString"
        assert feat["geometry"]["coordinates"] == [[-97.75, 30.25], [-97.74, 30.26]]

    def test_closed_area_way_becomes_polygon(self):
        w = _way(
            (0.0, 0.0),
            (1.0, 0.0),
            (1.0, 1.0),
            (0.0, 1.0),
            (0.0, 0.0),
            tags={"natural": "water"},
        )
        feat = _way_to_feature(w)
        assert feat is not None
        assert feat["geometry"]["type"] == "Polygon"
        # Polygon coordinates are [[ring], ...] - nested one level
        assert feat["geometry"]["coordinates"][0][0] == [0.0, 0.0]

    def test_closed_road_stays_a_linestring(self):
        # Closed loop of highway=residential is a cul-de-sac, not a polygon
        w = _way(
            (0.0, 0.0),
            (1.0, 0.0),
            (1.0, 1.0),
            (0.0, 0.0),
            tags={"highway": "residential"},
        )
        feat = _way_to_feature(w)
        assert feat is not None
        assert feat["geometry"]["type"] == "LineString"

    def test_empty_geometry_is_dropped(self):
        w = {"type": "way", "id": 1, "tags": {"highway": "residential"}, "geometry": []}
        assert _way_to_feature(w) is None

    def test_single_point_way_is_dropped(self):
        w = _way((0.0, 0.0), tags={"highway": "residential"})
        assert _way_to_feature(w) is None


# ---------------------------------------------------------------------------
# _relation_to_feature - multipolygon assembly end-to-end
# ---------------------------------------------------------------------------


_SQUARE = [(0, 0), (4, 0), (4, 4), (0, 4), (0, 0)]
_LINE = [(0, 0), (4, 4)]


def _member(role: str, coords: list[tuple[float, float]], *, ref: int = 0) -> dict:
    """Multipolygon relation member with inline geometry (as from `out geom;`)."""
    return {
        "type": "way",
        "ref": ref,
        "role": role,
        "geometry": [{"lat": lat, "lon": lon} for lon, lat in coords],
    }


# ---------------------------------------------------------------------------
# _assemble_rings - multipolygon ring stitching
# ---------------------------------------------------------------------------


class TestAssembleRings:
    def test_already_closed_ring_passes_through(self):
        ring = [(0, 0), (1, 0), (1, 1), (0, 0)]
        assert _assemble_rings([ring]) == [ring]

    def test_two_fragments_forward_stitch(self):
        # Two half-rings that share endpoints: (0,0)->(1,0)->(1,1) and (1,1)->(0,1)->(0,0)
        a = [(0, 0), (1, 0), (1, 1)]
        b = [(1, 1), (0, 1), (0, 0)]
        rings = _assemble_rings([a, b])
        assert len(rings) == 1
        assert rings[0][0] == rings[0][-1] == (0, 0)
        assert len(rings[0]) == 5

    def test_two_fragments_reverse_stitch(self):
        # b starts at the wrong end and needs to be reversed
        a = [(0, 0), (1, 0), (1, 1)]
        b_reversed = [(0, 0), (0, 1), (1, 1)]  # needs reversal to chain onto a
        rings = _assemble_rings([a, b_reversed])
        assert rings == [[(0, 0), (1, 0), (1, 1), (0, 1), (0, 0)]]

    def test_four_fragments_close_square(self):
        a = [(0, 0), (1, 0)]
        b = [(1, 0), (1, 1)]
        c = [(1, 1), (0, 1)]
        d = [(0, 1), (0, 0)]
        rings = _assemble_rings([a, b, c, d])
        assert rings == [[(0, 0), (1, 0), (1, 1), (0, 1), (0, 0)]]

    def test_fragments_listed_out_of_order_close(self):
        a = [(1, 0), (1, 1), (0, 1)]
        b = [(0, 0), (1, 0)]  # touches a's head
        c = [(0, 1), (0, 0)]
        rings = _assemble_rings([a, b, c])
        assert rings == [[(0, 0), (1, 0), (1, 1), (0, 1), (0, 0)]]

    def test_rings_sharing_a_vertex_stay_separate(self):
        # Two squares touching at (0, 0), their halves interleaved in member order.
        a = [(0, 0), (1, 0), (1, 1)]
        c = [(0, 0), (-1, 0), (-1, -1)]
        b = [(1, 1), (0, 1), (0, 0)]
        d = [(-1, -1), (0, -1), (0, 0)]
        rings = _assemble_rings([a, c, b, d])
        assert rings == [
            [(-1, -1), (0, -1), (0, 0), (-1, 0), (-1, -1)],
            [(0, 0), (1, 0), (1, 1), (0, 1), (0, 0)],
        ]

    def test_chain_through_a_shared_vertex_is_split(self):
        # The chain reaches (0, 0) with no way that closes it there, wanders into the
        # second square first, and comes back: the figure-8 splits into two rings.
        p = [(1, 1), (0, 1), (0, 0)]
        r = [(0, 0), (-1, 0), (-1, -1)]
        s = [(-1, -1), (0, -1), (0, 0)]
        q1 = [(0, 0), (1, 0)]
        q2 = [(1, 0), (1, 1)]
        rings = _assemble_rings([p, r, s, q1, q2])
        assert len(rings) == 2
        assert all(len(ring) == 5 and ring[0] == ring[-1] for ring in rings)
        assert all(len({tuple(pt) for pt in ring}) == 4 for ring in rings)

    def test_closed_way_through_a_vertex_twice_is_split(self):
        figure8 = [(0, 0), (1, 0), (1, 1), (2, 1), (2, 2), (1, 2), (1, 1), (0, 1), (0, 0)]
        assert sorted(_assemble_rings([figure8])) == [
            [(0, 0), (1, 0), (1, 1), (0, 1), (0, 0)],
            [(1, 1), (2, 1), (2, 2), (1, 2), (1, 1)],
        ]

    def test_loop_nested_in_its_sibling_becomes_a_hole(self):
        way = [(0, 0), (4, 0), (4, 4), (0, 4), (0, 0), (1, 2), (2, 1), (0, 0)]
        rel = {"type": "relation", "id": 2, "tags": {"type": "multipolygon"}}
        feat = _relation_to_feature({**rel, "members": [_member("outer", way)]})
        assert feat is not None
        assert feat["geometry"]["type"] == "Polygon"
        assert [abs(_signed_area(r)) for r in feat["geometry"]["coordinates"]] == [16, 1.5]

    @pytest.mark.parametrize(
        ("self_touching", "between", "expected"),
        [
            # A hole member around the nested loop: the loop is an island in that hole.
            ("outer", ("inner", [(0, 0), (4, 1), (1, 4), (0, 0)]), [[1.5], [100, 7.5]]),
            # An island member around the nested loop of a hole: the loop is the island's hole.
            ("inner", ("outer", [(0, 0), (4, 1), (1, 4), (0, 0)]), [[7.5, 1.5], [400, 100]]),
        ],
    )
    def test_nested_loop_keeps_its_role_inside_a_ring_between(
        self, self_touching, between, expected
    ):
        way = [(0, 0), (10, 0), (10, 10), (0, 10), (0, 0), (2, 1), (1, 2), (0, 0)]
        members = [_member(self_touching, way), _member(*between)]
        if self_touching == "inner":
            members.append(_member("outer", [(-5, -5), (15, -5), (15, 15), (-5, 15), (-5, -5)]))
        rel = {"type": "relation", "id": 2, "tags": {"type": "multipolygon"}}
        feat = _relation_to_feature({**rel, "members": members})
        assert feat is not None
        assert feat["geometry"]["type"] == "MultiPolygon"
        areas = [
            [abs(_signed_area(r)) for r in polygon] for polygon in feat["geometry"]["coordinates"]
        ]
        assert sorted(areas) == sorted(expected)

    @pytest.mark.parametrize("scale", [1e-7, 1e-5, 1.0])
    def test_ring_area_holds_at_centimeter_scale(self, scale):
        x, y = -97.123456789, 30.987654321
        b, c = [x + 1.0 * scale, y + 0.3 * scale], [x + 0.2 * scale, y + 0.9 * scale]
        (ax, ay), (bx, by) = [b[0] - x, b[1] - y], [c[0] - x, c[1] - y]
        expected = abs(ax * by - ay * bx) / 2
        assert abs(_signed_area([[x, y], b, c, [x, y]])) == pytest.approx(expected, rel=1e-9, abs=0)

    def test_back_and_forth_fragments_make_no_ring(self):
        assert _assemble_rings([[(0, 0), (1, 0)], [(1, 0), (0, 0)]]) == []

    def test_dangling_fragment_is_dropped(self):
        # Single unclosable segment produces no ring
        a = [(0, 0), (1, 0)]
        assert _assemble_rings([a]) == []

    def test_two_disjoint_rings(self):
        ring1 = [(0, 0), (1, 0), (1, 1), (0, 0)]
        ring2 = [(10, 10), (11, 10), (11, 11), (10, 10)]
        rings = _assemble_rings([ring1, ring2])
        assert len(rings) == 2


# ---------------------------------------------------------------------------
# _Chains - point tests against a ring
# ---------------------------------------------------------------------------


class TestRingContainsPoint:
    def _square(self) -> list[list[float]]:
        return [[0, 0], [10, 0], [10, 10], [0, 10], [0, 0]]

    def test_point_inside(self):
        assert _Chains(self._square()).contains([5, 5])

    def test_point_outside(self):
        assert not _Chains(self._square()).contains([15, 5])

    def test_point_far_outside(self):
        assert not _Chains(self._square()).contains([-5, -5])

    def test_point_level_with_a_vertex(self):
        # The ray from (2, 1) passes through the vertex (2, 2) of this triangle.
        triangle = [[0, 0], [4, 0], [2, 2], [0, 0]]
        assert _Chains(triangle).contains([2, 1])
        assert not _Chains(triangle).contains([2, 3])


class TestRelationToFeature:
    def test_non_multipolygon_is_dropped(self):
        rel = {
            "type": "relation",
            "id": 1,
            "tags": {"type": "route"},
            "members": [],
        }
        assert _relation_to_feature(rel) is None

    def test_boundary_relation_becomes_polygon(self):
        # Admin and protected-area boundaries carry outer ways plus label and subarea members.
        west = _member("outer", [(0, 0), (0, 10), (5, 10)], ref=1)
        east = _member("outer", [(5, 10), (10, 10), (10, 0), (0, 0)], ref=2)
        label = {"type": "node", "ref": 3, "role": "label", "lat": 5.0, "lon": 5.0}
        rel = {
            "type": "relation",
            "id": 9,
            "tags": {"type": "boundary", "boundary": "administrative", "admin_level": "8"},
            "members": [west, label, east],
        }
        feat = _relation_to_feature(rel)
        assert feat is not None
        assert feat["geometry"]["type"] == "Polygon"
        assert feat["properties"]["admin_level"] == "8"

    def test_simple_multipolygon_becomes_polygon(self):
        outer = _member(
            "outer",
            [(0, 0), (10, 0), (10, 10), (0, 10), (0, 0)],
        )
        rel = {
            "type": "relation",
            "id": 5,
            "tags": {"type": "multipolygon", "natural": "water"},
            "members": [outer],
        }
        feat = _relation_to_feature(rel)
        assert feat is not None
        assert feat["geometry"]["type"] == "Polygon"
        assert feat["id"] == "relation/5"
        # One ring = outer, no holes
        assert len(feat["geometry"]["coordinates"]) == 1

    def test_rings_follow_rfc7946_winding(self):
        clockwise_outer = _member("outer", [(0, 0), (0, 20), (20, 20), (20, 0), (0, 0)])
        ccw_inner = _member("inner", [(5, 5), (7, 5), (7, 7), (5, 7), (5, 5)])
        rel = {"type": "relation", "id": 3, "tags": {"type": "multipolygon"}}
        feat = _relation_to_feature({**rel, "members": [clockwise_outer, ccw_inner]})
        assert feat is not None
        shell, hole = feat["geometry"]["coordinates"]
        assert shell == [[0, 0], [20, 0], [20, 20], [0, 20], [0, 0]]
        assert hole == [[5, 5], [5, 7], [7, 7], [7, 5], [5, 5]]
        way = {
            "type": "way",
            "id": 4,
            "tags": {"building": "yes"},
            "geometry": [{"lat": y, "lon": x} for x, y in [(0, 0), (0, 1), (1, 1), (0, 0)]],
        }
        polygon = _way_to_feature(way)["geometry"]["coordinates"]  # pyright: ignore[reportOptionalSubscript]
        assert polygon == [[[0, 0], [1, 1], [0, 1], [0, 0]]]

    @pytest.mark.parametrize(
        ("shell", "hole", "area"),
        [
            # The shell's edge holds none of the hole's vertices.
            ([(0, 0), (4, 0), (4, 4), (0, 4)], [(1, 0), (2, 0), (2, 1), (1, 1)], 15),
            # The hole's edge spans a shell vertex.
            (
                [(0, 0), (1, 0), (2, 0), (3, 0), (4, 0), (4, 4), (0, 4)],
                [(1, 0), (3, 0), (3, 1), (1, 1)],
                14,
            ),
        ],
    )
    def test_shared_stretch_split_differently_still_cuts(self, shell, hole, area):
        outer = _member("outer", [*shell, shell[0]])
        inner = _member("inner", [*hole, hole[0]])
        rel = {"type": "relation", "id": 8, "tags": {"type": "multipolygon"}}
        feat = _relation_to_feature({**rel, "members": [outer, inner]})
        assert feat is not None
        assert [abs(_signed_area(r)) for r in feat["geometry"]["coordinates"]] == [area]

    def test_hole_on_shell_edge_becomes_a_notch(self):
        outer = _member("outer", [(0, 0), (1, 0), (2, 0), (4, 0), (4, 4), (0, 4), (0, 0)])
        inner = _member("inner", [(1, 0), (2, 0), (2, 1), (1, 1), (1, 0)])
        rel = {"type": "relation", "id": 8, "tags": {"type": "multipolygon"}}
        feat = _relation_to_feature({**rel, "members": [outer, inner]})
        assert feat is not None
        assert feat["geometry"]["type"] == "Polygon"
        (ring,) = feat["geometry"]["coordinates"]
        assert ring[0] == ring[-1]
        assert len(ring) == 9
        assert {tuple(p) for p in ring} == {
            (0, 0), (1, 0), (1, 1), (2, 1), (2, 0), (4, 0), (4, 4), (0, 4)
        }  # fmt: skip
        assert abs(_signed_area(ring)) == 15

    @pytest.mark.parametrize(
        ("holes", "area"),
        [
            # Two holes sharing a whole edge.
            ([[(1, 1), (2, 1), (2, 2), (1, 2)], [(2, 1), (3, 1), (3, 2), (2, 2)]], 2),
            # A hole vertex lies inside the other hole's edge.
            ([[(1, 1), (2, 1), (2, 2), (1, 2)], [(2, 1.5), (3, 1.5), (3, 3), (2, 3)]], 2.5),
            # Three holes in a row.
            (
                [
                    [(0.5, 1), (1.5, 1), (1.5, 2), (0.5, 2)],
                    [(1.5, 1), (2.5, 1), (2.5, 2), (1.5, 2)],
                    [(2.5, 1), (3.5, 1), (3.5, 2), (2.5, 2)],
                ],
                3,
            ),
        ],
    )
    def test_holes_sharing_an_edge_merge(self, holes, area):
        outer = _member("outer", [(0, 0), (4, 0), (4, 4), (0, 4), (0, 0)])
        inners = [_member("inner", [*h, h[0]], ref=i + 1) for i, h in enumerate(holes)]
        rel = {"type": "relation", "id": 14, "tags": {"type": "multipolygon"}}
        feat = _relation_to_feature({**rel, "members": [outer, *inners]})
        assert feat is not None
        _, hole = feat["geometry"]["coordinates"]
        assert _signed_area(hole) == -area

    @pytest.mark.parametrize("reverse", [False, True])
    def test_hole_beside_a_notch_joins_it_in_either_order(self, reverse):
        on_shell = _member("inner", [(1, 0), (2, 0), (2, 1), (1, 1), (1, 0)], ref=1)
        beside = _member("inner", [(1, 1), (2, 1), (2, 2), (1, 2), (1, 1)], ref=2)
        outer = _member("outer", [(0, 0), (4, 0), (4, 4), (0, 4), (0, 0)])
        holes = [beside, on_shell] if reverse else [on_shell, beside]
        rel = {"type": "relation", "id": 15, "tags": {"type": "multipolygon"}}
        feat = _relation_to_feature({**rel, "members": [outer, *holes]})
        assert feat is not None
        (ring,) = feat["geometry"]["coordinates"]
        assert _signed_area(ring) == 14

    def test_hole_with_every_vertex_on_the_cut_shell_is_cut(self):
        # Cutting the first hole puts (3, 3), the second's last free vertex, on the shell.
        outer = _member("outer", [(0, 0), (4, 0), (4, 4), (0, 4), (0, 0)])
        first = _member("inner", [(3, 1), (4, 1), (4, 3), (3, 3), (3, 1)], ref=1)
        second = _member("inner", [(0, 3), (3, 3), (3, 4), (0, 4), (0, 3)], ref=2)
        rel = {"type": "relation", "id": 16, "tags": {"type": "multipolygon"}}
        feat = _relation_to_feature({**rel, "members": [outer, first, second]})
        assert feat is not None
        assert feat["geometry"]["type"] == "MultiPolygon"
        assert sorted(_signed_area(p[0]) for p in feat["geometry"]["coordinates"]) == [1, 10]

    def test_multipolygon_with_inner_hole(self):
        # Outer 20x20 square, inner 2x2 hole fully contained
        outer = _member(
            "outer",
            [(0, 0), (20, 0), (20, 20), (0, 20), (0, 0)],
        )
        inner = _member(
            "inner",
            [(5, 5), (7, 5), (7, 7), (5, 7), (5, 5)],
        )
        rel = {
            "type": "relation",
            "id": 6,
            "tags": {"type": "multipolygon", "landuse": "basin"},
            "members": [outer, inner],
        }
        feat = _relation_to_feature(rel)
        assert feat is not None
        assert feat["geometry"]["type"] == "Polygon"
        # Two rings: [outer, inner]
        assert len(feat["geometry"]["coordinates"]) == 2

    def test_multipolygon_with_two_disjoint_outers_is_multipolygon(self):
        outer_a = _member(
            "outer",
            [(0, 0), (5, 0), (5, 5), (0, 5), (0, 0)],
        )
        outer_b = _member(
            "outer",
            [(100, 50), (105, 50), (105, 55), (100, 55), (100, 50)],
        )
        rel = {
            "type": "relation",
            "id": 7,
            "tags": {"type": "multipolygon", "natural": "water"},
            "members": [outer_a, outer_b],
        }
        feat = _relation_to_feature(rel)
        assert feat is not None
        assert feat["geometry"]["type"] == "MultiPolygon"
        assert len(feat["geometry"]["coordinates"]) == 2

    def test_hole_goes_to_innermost_shell(self):
        # Lake (0..10) with an island (2..8) that holds a pond (4..6): the pond is a hole
        # of the island shell (3..7), listed after the lake.
        lake = _member("outer", [(0, 0), (10, 0), (10, 10), (0, 10), (0, 0)])
        island_hole = _member("inner", [(2, 2), (8, 2), (8, 8), (2, 8), (2, 2)])
        island = _member("outer", [(3, 3), (7, 3), (7, 7), (3, 7), (3, 3)])
        pond = _member("inner", [(4, 4), (6, 4), (6, 6), (4, 6), (4, 4)])
        rel = {
            "type": "relation",
            "id": 9,
            "tags": {"type": "multipolygon", "natural": "water"},
            "members": [lake, island, island_hole, pond],
        }
        feat = _relation_to_feature(rel)
        assert feat is not None
        polygons = feat["geometry"]["coordinates"]
        by_shell = {tuple(poly[0][0]): [ring[0] for ring in poly[1:]] for poly in polygons}
        assert by_shell == {(0, 0): [[2, 2]], (3, 3): [[4, 4]]}

    def test_hole_touching_the_shell_edge_is_kept(self):
        # The hole's first vertex lies on the shell's top edge.
        outer = _member("outer", [(0, 0), (10, 0), (10, 10), (0, 10), (0, 0)])
        inner = _member("inner", [(5, 10), (6, 8), (4, 8), (5, 10)])
        rel = {
            "type": "relation",
            "id": 10,
            "tags": {"type": "multipolygon", "natural": "water"},
            "members": [outer, inner],
        }
        feat = _relation_to_feature(rel)
        assert feat is not None
        assert len(feat["geometry"]["coordinates"]) == 2

    def test_island_filling_its_hole_leaves_the_lake_whole(self):
        # The island's shell and the lake's hole are the same ring, as when one way
        # serves both roles: the two cancel.
        ring = [(2, 2), (8, 2), (8, 8), (2, 8), (2, 2)]
        lake = _member("outer", [(0, 0), (10, 0), (10, 10), (0, 10), (0, 0)])
        rel = {
            "type": "relation",
            "id": 11,
            "tags": {"type": "multipolygon", "natural": "water"},
            "members": [lake, _member("inner", ring), _member("outer", ring)],
        }
        feat = _relation_to_feature(rel)
        assert feat is not None
        assert feat["geometry"]["type"] == "Polygon"
        assert [_signed_area(r) for r in feat["geometry"]["coordinates"]] == [100]

    def test_member_with_another_role_is_ignored(self):
        outer = _member("outer", [(0, 0), (10, 0), (10, 10), (0, 10), (0, 0)])
        other = _member("subarea", [(20, 20), (30, 20), (30, 30), (20, 30), (20, 20)])
        rel = {
            "type": "relation",
            "id": 12,
            "tags": {"type": "multipolygon", "natural": "water"},
            "members": [outer, other],
        }
        feat = _relation_to_feature(rel)
        assert feat is not None
        assert feat["geometry"]["type"] == "Polygon"

    def test_member_without_a_role_is_outer(self):
        rel = {
            "type": "relation",
            "id": 13,
            "tags": {"type": "multipolygon", "natural": "water"},
            "members": [_member("", [(0, 0), (10, 0), (10, 10), (0, 10), (0, 0)])],
        }
        feat = _relation_to_feature(rel)
        assert feat is not None
        assert feat["geometry"]["type"] == "Polygon"

    def test_fragmented_outer_is_stitched(self):
        # Outer built from 4 open segments
        a = _member("outer", [(0, 0), (10, 0)])
        b = _member("outer", [(10, 0), (10, 10)])
        c = _member("outer", [(10, 10), (0, 10)])
        d = _member("outer", [(0, 10), (0, 0)])
        rel = {
            "type": "relation",
            "id": 8,
            "tags": {"type": "multipolygon", "natural": "water"},
            "members": [a, b, c, d],
        }
        feat = _relation_to_feature(rel)
        assert feat is not None
        assert feat["geometry"]["type"] == "Polygon"


# ---------------------------------------------------------------------------
# elements_to_features - public entry point
# ---------------------------------------------------------------------------


class TestElementsToFeatures:
    def test_empty_responses(self):
        fc = elements_to_features([])
        assert fc == {"type": "FeatureCollection", "features": []}

    def test_empty_elements_in_response(self):
        fc = elements_to_features([{"elements": []}, {"elements": []}])
        assert fc == {"type": "FeatureCollection", "features": []}

    def test_orphan_nodes_are_dropped_tagged_ways_kept(self):
        response = {
            "elements": [
                # orphan untagged node (geometry-only vertex)
                {"type": "node", "id": 1, "lat": 30.25, "lon": -97.75},
                # tagged way that becomes a LineString
                _way((-97.75, 30.25), (-97.74, 30.26), tags={"highway": "residential"}),
                # tagged node that becomes a Point
                {
                    "type": "node",
                    "id": 2,
                    "lat": 30.25,
                    "lon": -97.75,
                    "tags": {"highway": "traffic_signals"},
                },
            ]
        }
        fc = elements_to_features([response])
        assert len(fc["features"]) == 2
        geom_types = {f["geometry"]["type"] for f in fc["features"]}
        assert geom_types == {"LineString", "Point"}

    def test_null_geometry_point_drops_only_its_element(self):
        # Overpass sends null for a node it does not hold, e.g. at a regional extract's edge.
        broken = {
            "type": "way",
            "id": 1,
            "tags": {"highway": "residential"},
            "geometry": [{"lat": 0.0, "lon": 0.0}, None, {"lat": 1.0, "lon": 1.0}],
        }
        rel = {
            "type": "relation",
            "id": 2,
            "tags": {"type": "multipolygon", "natural": "water"},
            "members": [
                _member("outer", [(0, 0), (10, 0), (10, 10), (0, 10), (0, 0)]),
                {
                    "type": "way",
                    "ref": 3,
                    "role": "inner",
                    "geometry": [{"lat": 2.0, "lon": 2.0}, None],
                },
            ],
        }
        good = _way((0, 0), (1, 1), way_id=4, tags={"highway": "residential"})
        fc = elements_to_features([{"elements": [broken, rel, good]}])
        assert sorted(f["id"] for f in fc["features"]) == ["relation/2", "way/4"]

    def test_complete_copy_wins_over_one_with_a_missing_node(self):
        complete = _way((0, 0), (1, 1), way_id=5, tags={"highway": "residential"})
        broken = {**complete, "geometry": [complete["geometry"][0], None]}
        outer = _member("outer", [(0, 0), (10, 0), (10, 10), (0, 10), (0, 0)])
        inner = _member("inner", [(4, 4), (6, 4), (6, 6), (4, 6), (4, 4)])
        rel = {"type": "relation", "id": 6, "tags": {"type": "multipolygon", "natural": "water"}}
        rel_broken = {**rel, "members": [outer, {**inner, "geometry": [None]}]}
        rel_complete = {**rel, "members": [outer, inner]}
        fc = elements_to_features(
            [{"elements": [broken, rel_broken]}, {"elements": [complete, rel_complete]}]
        )
        by_id = {f["id"]: f for f in fc["features"]}
        assert set(by_id) == {"way/5", "relation/6"}
        assert len(by_id["relation/6"]["geometry"]["coordinates"]) == 2

    def test_copy_that_converts_wins_when_every_copy_is_incomplete(self):
        outer = _member("outer", [(0, 0), (10, 0), (10, 10), (0, 10), (0, 0)])
        inner = _member("inner", [(4, 4), (6, 4), (6, 6), (4, 6), (4, 4)], ref=1)
        rel = {"type": "relation", "id": 6, "tags": {"type": "multipolygon", "natural": "water"}}
        broken_outer = {**rel, "members": [{**outer, "geometry": [None]}, inner]}
        broken_inner = {**rel, "members": [outer, {**inner, "geometry": []}]}
        no_members = {**rel, "members": []}
        for order in ([broken_outer, broken_inner], [broken_inner, no_members]):
            fc = elements_to_features([{"elements": [el]} for el in order])
            assert len(fc["features"]) == 1
            assert len(fc["features"][0]["geometry"]["coordinates"]) == 1

    def test_ranking_ignores_members_that_are_not_rings(self):
        outer = _member("outer", [(0, 0), (10, 0), (10, 10), (0, 10), (0, 0)])
        inner = _member("inner", [(4, 4), (6, 4), (6, 6), (4, 6), (4, 4)], ref=1)
        sub = {**_member("subarea", [(0, 0), (1, 1)], ref=2), "geometry": []}
        rel = {"type": "relation", "id": 7, "tags": {"type": "boundary", "boundary": "x"}}
        whole = {**rel, "members": [outer, inner, sub, {**sub, "ref": 3}]}
        no_hole = {**rel, "members": [outer, {**inner, "geometry": [None]}]}
        for order in ([whole, no_hole], [no_hole, whole]):
            fc = elements_to_features([{"elements": [el]} for el in order])
            assert len(fc["features"][0]["geometry"]["coordinates"]) == 2

    def test_complete_copy_wins_over_one_with_no_geometry(self):
        complete = _way((0, 0), (1, 1), way_id=5, tags={"highway": "residential"})
        outer = _member("outer", [(0, 0), (10, 0), (10, 10), (0, 10), (0, 0)])
        inner = _member("inner", [(4, 4), (6, 4), (6, 6), (4, 6), (4, 4)])
        rel = {"type": "relation", "id": 6, "tags": {"type": "multipolygon", "natural": "water"}}
        empty = [
            {**complete, "geometry": []},
            {**rel, "members": [outer, {**inner, "geometry": []}]},
        ]
        fc = elements_to_features(
            [{"elements": empty}, {"elements": [complete, {**rel, "members": [outer, inner]}]}]
        )
        by_id = {f["id"]: f for f in fc["features"]}
        assert set(by_id) == {"way/5", "relation/6"}
        assert len(by_id["relation/6"]["geometry"]["coordinates"]) == 2

    def test_complete_copy_that_fills_nothing_wins(self):
        outer = _member("outer", [(0, 0), (4, 0), (4, 4), (0, 4), (0, 0)])
        left = _member("inner", [(0, 0), (2, 0), (2, 4), (0, 4), (0, 0)], ref=1)
        right = _member("inner", [(2, 0), (4, 0), (4, 2), (4, 4), (2, 4), (2, 0)], ref=2)
        broken = {
            **right,
            "geometry": [None if p["lon"] == 4 and p["lat"] == 2 else p for p in right["geometry"]],
        }
        rel = {"type": "relation", "id": 8, "tags": {"type": "multipolygon"}}
        complete = {**rel, "members": [outer, left, right]}
        incomplete = {**rel, "members": [outer, left, broken]}
        for order in ([complete], [complete, incomplete], [incomplete, complete]):
            fc = elements_to_features([{"elements": [el]} for el in order])
            assert fc["features"] == []

    def test_complete_copy_whose_outer_edges_cancel_wins(self):
        square = [(0, 0), (4, 0), (4, 4), (0, 4), (0, 0)]
        dense = _member("outer", [(0, 0), (2, 0), *square[1:]], ref=1)
        hole = {"lat": 0, "lon": 2}
        broken = {**dense, "geometry": [None if p == hole else p for p in dense["geometry"]]}
        rel = {"type": "relation", "id": 8, "tags": {"type": "multipolygon"}}
        complete = {**rel, "members": [_member("outer", square), dense]}
        incomplete = {**rel, "members": [_member("outer", square), broken]}
        assert len(elements_to_features([{"elements": [incomplete]}])["features"]) == 1
        for order in ([complete], [complete, incomplete], [incomplete, complete]):
            fc = elements_to_features([{"elements": [el]} for el in order])
            assert fc["features"] == []

    @pytest.mark.parametrize(
        ("outers", "features"),
        [([_LINE, _LINE], 0), ([_SQUARE, _SQUARE, [(4, 4), (6, 6)]], 1)],
        ids=["doubled open path", "doubled ring and a stray path"],
    )
    def test_complete_copy_wins_only_when_every_outer_edge_cancels(self, outers, features):
        rel = {"type": "relation", "id": 8, "tags": {"type": "multipolygon"}}
        complete = {**rel, "members": [_member("outer", w, ref=i) for i, w in enumerate(outers)]}
        hole = {**_member("inner", [(1, 1), (2, 1), (2, 2), (1, 1)], ref=9), "geometry": [None]}
        incomplete = {**rel, "members": [_member("outer", _SQUARE), hole]}
        for order in ([complete, incomplete], [incomplete, complete]):
            fc = elements_to_features([{"elements": [el]} for el in order])
            assert len(fc["features"]) == features

    @pytest.mark.parametrize(
        "members",
        [
            [{"type": "node", "ref": 3, "role": "label"}],
            [_member("subarea", [(0, 0), (4, 0), (4, 4), (0, 4), (0, 0)])],
            [_member("inner", [(1, 1), (2, 1), (2, 2), (1, 2), (1, 1)])],
            [_member("outer", [(0, 0)])],
            [_member("outer", [(0, 0), (4, 4)])],
        ],
        ids=["label node", "ignored role", "inner only", "one point", "unclosable"],
    )
    def test_copy_with_no_outer_ring_never_wins(self, members):
        outer = _member("outer", [(0, 0), (4, 0), (4, 4), (0, 4), (0, 0)])
        inner = _member("inner", [(1, 1), (2, 1), (2, 2), (1, 2), (1, 1)], ref=1)
        rel = {"type": "relation", "id": 8, "tags": {"type": "multipolygon"}}
        hollow = {**rel, "members": members}
        complete = {**rel, "members": [outer]}
        incomplete = {**rel, "members": [outer, {**inner, "geometry": [None]}]}
        for usable in (complete, incomplete):
            for order in ([hollow, usable], [usable, hollow]):
                fc = elements_to_features([{"elements": [el]} for el in order])
                assert len(fc["features"]) == 1

    def test_unknown_element_type_is_skipped(self):
        fc = elements_to_features([{"elements": [{"type": "bogus", "id": 1}]}])
        assert fc["features"] == []

    def test_deduplicates_elements_across_responses(self):
        # Same (type, id) appearing in two responses is emitted once.
        way = _way((-97.75, 30.25), (-97.74, 30.26), way_id=42, tags={"highway": "residential"})
        fc = elements_to_features([{"elements": [way]}, {"elements": [way]}])
        assert len(fc["features"]) == 1
        assert fc["features"][0]["id"] == "way/42"

    @pytest.mark.xdist_group("timing")
    def test_remark_is_logged(self, caplog, monkeypatch):
        import logging

        from tiny_osm._logging import logger

        # tiny_osm's logger has propagate=False so caplog (which hooks the root
        # logger) needs propagation re-enabled for the test.
        monkeypatch.setattr(logger, "propagate", True)
        response = {"remark": "runtime error: Query timed out", "elements": []}
        with caplog.at_level(logging.WARNING, logger="tiny_osm"):
            elements_to_features([response])
        assert any("Query timed out" in rec.message for rec in caplog.records)


def test_hole_vertex_beside_a_sloping_shell_edge_stays_a_hole():
    # (0.3, 0.5) lies on the shell's sloping edge only up to rounding; the hole stays.
    outer = _member("outer", [(0, 0), (0.9, 1.5), (0, 1.5), (0, 0)])
    inner = _member("inner", [(0.3, 0.5), (0.3, 1.275), (0.09, 1.305), (0.3, 0.5)], ref=1)
    rel = {"type": "relation", "id": 1, "tags": {"type": "multipolygon"}, "members": [outer, inner]}
    feature = _relation_to_feature(rel)
    assert feature is not None
    assert len(feature["geometry"]["coordinates"]) == 2


def test_hole_on_a_sloping_shell_edge_becomes_a_notch():
    # (0.03, 0.07) and (0.06, 0.14) lie on the edge to (0.3, 0.7) only up to rounding.
    outer = _member("outer", [(0, 0), (0.3, 0), (0.3, 0.7), (0, 0)])
    inner = _member("inner", [(0.03, 0.07), (0.06, 0.14), (0.06, 0.07), (0.03, 0.07)], ref=1)
    rel = {"type": "relation", "id": 1, "tags": {"type": "multipolygon"}, "members": [outer, inner]}
    feature = _relation_to_feature(rel)
    assert feature is not None
    (ring,) = feature["geometry"]["coordinates"]
    assert _signed_area(ring) == pytest.approx(0.105 - 0.00105)


def _grows_linearly(run: Callable[[int], float], n: int) -> None:
    """Fail when *run(n)* takes far more than 4x *run(n // 4)*; quadratic work takes 16x."""
    small = min(run(n // 4) for _ in range(2))
    large = min(run(n) for _ in range(2))  # the faster of two, as a shared CI runner can stall one
    assert large < 8 * small + 0.01


@pytest.mark.xdist_group("timing")
def test_large_relation_assembles_in_linear_time():
    """A detailed lake with an island, split into two-point members, stays linear."""
    import math

    def run(n: int) -> float:
        def circle(r: float) -> list[list[float]]:
            step = 2 * math.pi / n
            pts = [[r * math.cos(step * i), r * math.sin(step * i)] for i in range(n)]
            return [*pts, pts[0]]

        shell, hole = circle(1.0), circle(0.5)
        members = [_member("outer", [a, b], ref=i) for i, (a, b) in enumerate(pairwise(shell))]
        members.append(_member("inner", hole, ref=len(members)))
        rel = {"type": "relation", "id": 1, "tags": {"type": "multipolygon"}, "members": members}
        start = time.perf_counter()
        feature = _relation_to_feature(rel)
        elapsed = time.perf_counter() - start
        assert feature is not None
        assert len(feature["geometry"]["coordinates"]) == 2
        return elapsed

    _grows_linearly(run, 8000)


@pytest.mark.xdist_group("timing")
def test_hole_on_a_dense_horizontal_shell_edge_cuts_in_linear_time():
    """A notch along a horizontal shell edge of 8,000 vertices stays linear."""

    def run(n: int) -> float:
        bottom = [(i / n, 0.0) for i in range(n + 1)]
        on_edge = bottom[n // 4 : 3 * n // 4 + 1]
        hole = [*on_edge, (0.75, 0.5), (0.25, 0.5), on_edge[0]]
        outer = _member("outer", [*bottom, (1, 1), (0, 1), (0, 0)])
        rel = {"type": "relation", "id": 1, "tags": {"type": "multipolygon"}}
        start = time.perf_counter()
        feature = _relation_to_feature({**rel, "members": [outer, _member("inner", hole, ref=1)]})
        elapsed = time.perf_counter() - start
        assert feature is not None
        assert len(feature["geometry"]["coordinates"]) == 1
        return elapsed

    _grows_linearly(run, 8000)


@pytest.mark.xdist_group("timing")
def test_many_ways_at_one_endpoint_stitch_in_linear_time():
    """16,000 rings that each pass through (0, 0) as two open ways stay linear."""

    def run(n: int) -> float:
        ways = []
        for i in range(n):
            q = (i + 1.0, 1.0)
            ways += [[q, (i + 0.5, 2.0), (0.0, 0.0)], [(0.0, 0.0), (i + 0.5, 0.5), q]]
        start = time.perf_counter()
        rings = _assemble_rings(ways)
        elapsed = time.perf_counter() - start
        assert len(rings) == n
        return elapsed

    _grows_linearly(run, 16000)


def _timed(outers: list, inners: list) -> tuple[list, float]:
    """The polygons of a relation of *outers* and *inners*, and the seconds they took."""
    members = [_member("outer", r, ref=i) for i, r in enumerate(outers)]
    members += [_member("inner", r, ref=len(members) + i) for i, r in enumerate(inners)]
    rel = {"type": "relation", "id": 1, "tags": {"type": "multipolygon"}, "members": members}
    start = time.perf_counter()
    feature = _relation_to_feature(rel)
    elapsed = time.perf_counter() - start
    assert feature is not None
    geometry = feature["geometry"]
    coords = geometry["coordinates"]
    return ([coords] if geometry["type"] == "Polygon" else coords), elapsed


@pytest.mark.xdist_group("timing")
def test_column_of_holes_places_in_linear_time():
    """16,000 holes stacked in one column stay linear."""

    def run(n: int) -> float:
        k = 1e-3  # keeps the column inside WGS84's range
        top = (2 * n + 1) * k
        shell = [(0.0, 0.0), (2 * k, 0.0), (2 * k, top), (0.0, top), (0.0, 0.0)]
        holes = [
            [(0.5 * k, y * k), (1.5 * k, y * k), (1.5 * k, (y + 1) * k), (0.5 * k, (y + 1) * k)]
            for y in range(1, 2 * n, 2)
        ]
        polygons, elapsed = _timed([shell], [[*h, h[0]] for h in holes])
        assert len(polygons[0]) == n + 1
        return elapsed

    _grows_linearly(run, 16000)


def test_holes_of_two_shells_sharing_an_edge_stay_apart():
    left = _member("outer", [(0, 0), (2, 0), (2, 2), (0, 2), (0, 0)], ref=1)
    right = _member("outer", [(2, 0), (4, 0), (4, 2), (2, 2), (2, 0)], ref=2)
    left_hole = _member("inner", [(2, 0), (2, 2), (1, 1), (2, 0)], ref=3)
    right_hole = _member("inner", [(2, 0), (3, 1), (2, 2), (2, 0)], ref=4)
    rel = {"type": "relation", "id": 17, "tags": {"type": "multipolygon"}}
    feat = _relation_to_feature({**rel, "members": [left, right, left_hole, right_hole]})
    assert feat is not None
    polygons = feat["geometry"]["coordinates"]
    assert [len(p) for p in polygons] == [1, 1]
    assert sum(_signed_area(p[0]) for p in polygons) == 6


def test_holes_filling_their_shell_leave_only_the_island():
    shell = _member("outer", [(0, 0), (4, 0), (4, 2), (0, 2), (0, 0)], ref=1)
    left = _member("inner", [(0, 0), (2, 0), (2, 2), (0, 2), (0, 0)], ref=2)
    right = _member("inner", [(2, 0), (4, 0), (4, 2), (2, 2), (2, 0)], ref=3)
    island = _member("outer", [(0.5, 0.5), (1.5, 0.5), (1.5, 1.5), (0.5, 1.5), (0.5, 0.5)], ref=4)
    rel = {"type": "relation", "id": 18, "tags": {"type": "multipolygon"}}
    feat = _relation_to_feature({**rel, "members": [shell, left, right, island]})
    assert feat is not None
    assert feat["geometry"]["type"] == "Polygon"
    assert [_signed_area(r) for r in feat["geometry"]["coordinates"]] == [1]


@pytest.mark.xdist_group("timing")
def test_holes_around_gaps_merge_in_linear_time():
    """A strip of holes three cells tall that encloses 640 gaps leaves them as islands, linearly."""

    def cell(x: float, y: float) -> list[tuple[float, float]]:
        return [(x, y), (x + 1, y), (x + 1, y + 1), (x, y + 1), (x, y)]

    def run(k: int) -> float:
        middle = [cell(x, 1) for x in range(0, 2 * k + 1, 2)]
        rows = [cell(x, y) for y in (0, 2) for x in range(2 * k + 1)]
        holes = [*middle[1:-1], middle[0], middle[-1], *rows]
        shell = [(-1, -1), (2 * k + 2, -1), (2 * k + 2, 4), (-1, 4), (-1, -1)]
        # Divided by 100, the strip fits inside WGS84's range.
        small = [[(x / 100, y / 100) for x, y in r] for r in [shell, *holes]]
        polygons, elapsed = _timed(small[:1], small[1:])
        assert sorted(len(p) for p in polygons) == [1] * k + [2]
        areas = sorted(_signed_area(p[0]) * 1e4 for p in polygons)
        assert areas == pytest.approx([1] * k + [(2 * k + 3) * 5])
        return elapsed

    _grows_linearly(run, 640)


def test_flat_hole_on_a_cut_shell_edge_keeps_the_shell():
    # The flat inner ring runs along x = 1, which the notch puts on the shell's edge.
    outer = _member("outer", [(0, 0), (4, 0), (4, 4), (0, 4), (0, 0)])
    notch = _member("inner", [(1, 0), (3, 0), (3, 2), (1, 2), (1, 0)], ref=1)
    flat = _member("inner", [(1, 0), (1, 4), (1, 2), (1, 0)], ref=2)
    rel = {"type": "relation", "id": 19, "tags": {"type": "multipolygon"}}
    feat = _relation_to_feature({**rel, "members": [outer, notch, flat]})
    assert feat is not None
    (ring,) = feat["geometry"]["coordinates"]
    assert _signed_area(ring) == 12


@pytest.mark.xdist_group("timing")
def test_hole_on_a_dense_edge_beside_a_long_sloping_edge_cuts_fast():
    """The closing edge of this triangle spans the whole dense base in x."""

    def run(n: int) -> float:
        bottom = [(i / n, 0.0) for i in range(n + 1)]
        on_edge = bottom[n // 4 : 3 * n // 4 + 1]
        hole = [*on_edge, (0.75, 0.1), (0.25, 0.1), on_edge[0]]
        outer = _member("outer", [*bottom, (1, 1), (0, 0)])
        rel = {"type": "relation", "id": 1, "tags": {"type": "multipolygon"}}
        start = time.perf_counter()
        feature = _relation_to_feature({**rel, "members": [outer, _member("inner", hole, ref=1)]})
        elapsed = time.perf_counter() - start
        assert feature is not None
        assert len(feature["geometry"]["coordinates"]) == 1
        return elapsed

    _grows_linearly(run, 8000)


@pytest.mark.parametrize("order", list(permutations(range(4))))
def test_holes_merge_only_with_holes_of_their_own_shell(order):
    left = _member("outer", [(0, 0), (4, 0), (4, 4), (0, 4), (0, 0)], ref=1)
    right = _member("outer", [(4, 0), (8, 0), (8, 4), (4, 4), (4, 0)], ref=2)
    holes = [
        [(2, 1), (3, 1), (3, 3), (2, 3), (2, 1)],
        [(4, 0), (4, 4), (3, 3), (3, 1), (4, 0)],  # on the left shell's edge, beside the first
        [(4, 0), (5, 1), (5, 3), (4, 4), (4, 0)],  # on the right shell's edge, beside the last
        [(5, 1), (6, 1), (6, 3), (5, 3), (5, 1)],
    ]
    inners = [_member("inner", holes[i], ref=3 + i) for i in order]
    rel = {"type": "relation", "id": 20, "tags": {"type": "multipolygon"}}
    feat = _relation_to_feature({**rel, "members": [left, right, *inners]})
    assert feat is not None
    polygons = feat["geometry"]["coordinates"]
    assert [len(p) for p in polygons] == [1, 1]
    assert [_signed_area(p[0]) for p in polygons] == [11, 11]


@pytest.mark.parametrize(
    "holes",
    [
        [[(0, 2), (2, 0), (4, 2), (2, 4), (0, 2)]],
        [[(0, 2), (2, 0), (4, 2), (0, 2)], [(0, 2), (4, 2), (2, 4), (0, 2)]],
    ],
)
def test_hole_touching_its_shell_at_points_splits_the_shell(holes):
    outer = _member("outer", [(0, 0), (4, 0), (4, 4), (0, 4), (0, 0)])
    inners = [_member("inner", h, ref=i + 1) for i, h in enumerate(holes)]
    rel = {"type": "relation", "id": 21, "tags": {"type": "multipolygon"}}
    feat = _relation_to_feature({**rel, "members": [outer, *inners]})
    assert feat is not None
    polygons = feat["geometry"]["coordinates"]
    assert [len(p) for p in polygons] == [1, 1, 1, 1]
    assert [len(p[0]) for p in polygons] == [4, 4, 4, 4]
    assert [_signed_area(p[0]) for p in polygons] == [2, 2, 2, 2]


@pytest.mark.parametrize("order", list(permutations(range(3))))
def test_hole_with_vertices_inside_touching_its_shell_at_points_splits_it(order):
    # (1, 1) lies inside the shell, on the hole's edge from (0, 2) to (2, 0).
    members = [
        _member("outer", [(0, 0), (4, 0), (4, 4), (0, 4), (0, 0)]),
        _member("inner", [(2, 0), (4, 2), (2, 4)], ref=1),
        _member("inner", [(2, 4), (0, 2), (1, 1), (2, 0)], ref=2),
    ]
    rel = {"type": "relation", "id": 23, "tags": {"type": "multipolygon"}}
    feat = _relation_to_feature({**rel, "members": [members[i] for i in order]})
    assert feat is not None
    polygons = feat["geometry"]["coordinates"]
    assert [len(p) for p in polygons] == [1, 1, 1, 1]
    assert sorted(len(p[0]) for p in polygons) == [4, 4, 4, 5]
    assert [_signed_area(p[0]) for p in polygons] == [2, 2, 2, 2]


@pytest.mark.parametrize("order", list(permutations(range(3))))
def test_hole_left_touching_a_cut_shell_at_points_splits_it(order):
    # The notch puts (2, 2) on the shell, so the first hole meets it at four points.
    members = [
        _member("outer", [(0, 0), (4, 0), (4, 4), (0, 4), (0, 0)]),
        _member("inner", [(2, 2), (4, 3), (2, 4), (0, 3), (2, 2)], ref=1),
        _member("inner", [(1, 0), (3, 0), (3, 2), (1, 2), (1, 0)], ref=2),
    ]
    rel = {"type": "relation", "id": 22, "tags": {"type": "multipolygon"}}
    feat = _relation_to_feature({**rel, "members": [members[i] for i in order]})
    assert feat is not None
    polygons = feat["geometry"]["coordinates"]
    assert [len(p) for p in polygons] == [1, 1, 1, 1]
    assert sorted(_signed_area(p[0]) for p in polygons) == [1, 1, 3, 3]


@pytest.mark.xdist_group("timing")
def test_tall_and_short_holes_side_by_side_place_in_linear_time():
    """9,600 thin holes, every third 9,600 times taller than the rest, stay linear."""

    def run(n: int) -> float:
        s = 1e-4
        holes = [
            [
                (2 * i * s, 0.0),
                ((2 * i + 1) * s, 0.0),
                ((2 * i + 1) * s, h),
                (2 * i * s, h),
                (2 * i * s, 0.0),
            ]
            for i in range(n)
            for h in [s * (n if i % 3 == 0 else 1)]
        ]
        top = (n + 1) * s
        shell = [(-s, -s), (2 * n * s, -s), (2 * n * s, top), (-s, top), (-s, -s)]
        polygons, elapsed = _timed([shell], holes)
        assert len(polygons[0]) == n + 1
        return elapsed

    _grows_linearly(run, 9600)


@pytest.mark.xdist_group("timing")
def test_hole_beside_many_shells_places_in_linear_time():
    """A hole of 4,000 vertices beside 4,000 small shells stays linear."""

    def run(n: int) -> float:
        k = 1 / 32  # keeps the shells inside WGS84's range
        shells = [[(x, 0.0), (x + 0.5, 0.0), (x + 0.5, 0.5), (x, 0.5), (x, 0.0)] for x in range(n)]
        shells.append([(0.0, 1.0), (n, 1.0), (n, 3.0), (0.0, 3.0), (0.0, 1.0)])
        hole = [(0.5 + x / 2, 1.5) for x in range(2 * n - 2)]
        hole += [(n - 1.0, 2.5), (0.5, 2.5), (0.5, 1.5)]
        scaled = [[(x * k, y) for x, y in ring] for ring in shells]
        polygons, elapsed = _timed(scaled, [[(x * k, y) for x, y in hole]])
        assert sorted(len(p) for p in polygons) == [1] * n + [2]
        return elapsed

    _grows_linearly(run, 4000)


@pytest.mark.xdist_group("timing")
def test_small_holes_beside_a_dense_shell_edge_place_in_linear_time():
    """8,000 small holes, each just above one of the 8,000 edges of the shell's base."""

    def run(n: int) -> float:
        shell = [*[(i / n, 0.0) for i in range(n + 1)], (1, 1), (0, 1), (0, 0)]
        holes = [
            [
                ((i + a) / n, b / n)
                for a, b in [(0.1, 0.1), (0.9, 0.1), (0.9, 0.8), (0.1, 0.8), (0.1, 0.1)]
            ]
            for i in range(n)
        ]
        polygons, elapsed = _timed([shell], holes)
        assert len(polygons[0]) == n + 1
        return elapsed

    _grows_linearly(run, 8000)


@pytest.mark.xdist_group("timing")
def test_holes_inside_a_jagged_shell_place_in_linear_time():
    """8,000 holes over a zigzag base of 8,000 edges, each edge its own chain, stay linear."""

    def run(n: int) -> float:
        s = 1e-4
        shell = [
            *[(i * s, (i % 2) * s) for i in range(n + 1)],
            (n * s, 1.0),
            (0.0, 1.0),
            (0.0, 0.0),
        ]
        holes = [
            [(x0, 0.3), (x0 + s / 2, 0.3), (x0 + s / 2, 0.4), (x0, 0.4), (x0, 0.3)]
            for x0 in (i * s for i in range(1, n))
        ]
        polygons, elapsed = _timed([shell], holes)
        assert len(polygons[0]) == n
        return elapsed

    _grows_linearly(run, 8000)


@pytest.mark.xdist_group("timing")
def test_crossing_inner_rings_inside_a_jagged_shell_check_it_in_linear_time():
    """1,600 pairs of crossing inner rings under a zigzag top of 8,000 edges stay linear."""

    def run(n: int) -> float:
        s = 1e-4
        top = [((5 * n - i) * s, (10 + i % 2) * s) for i in range(5 * n + 1)]
        members = [_member("outer", [(0.0, 0.0), (5 * n * s, 0.0), *top, (0.0, 0.0)])]
        for i in range(n):
            x = 5 * i * s
            for k, (x0, y0) in enumerate([(x + s, s), (x + 2 * s, 2 * s)]):
                ring = [(x0, y0), (x0 + 2 * s, y0), (x0 + 2 * s, y0 + 2 * s), (x0, y0 + 2 * s)]
                members.append(_member("inner", [*ring, ring[0]], ref=2 * i + k + 1))
        rel = {"type": "relation", "id": 1, "tags": {"type": "multipolygon"}, "members": members}
        start = time.perf_counter()
        feature = _relation_to_feature(rel)
        elapsed = time.perf_counter() - start
        assert feature is not None
        assert len(feature["geometry"]["coordinates"]) > n
        return elapsed

    _grows_linearly(run, 1600)


@pytest.mark.parametrize(
    ("shells", "n", "parts"),
    [
        (
            lambda n: [
                [
                    (0.0, i / 1e4),
                    (1.0, 1 + i / 1e4),
                    (1.0, 1 + (i + 0.5) / 1e4),
                    (0.0, (i + 0.5) / 1e4),
                ]
                for i in range(n)
            ],
            800,
            lambda n: n,
        ),
        (
            lambda n: [[(0.0, 0.0), (1.0, i / 16), (1.0, (i + 0.5) / 16)] for i in range(n)],
            640,
            lambda n: n,
        ),
        (
            lambda n: [[(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)]] * (2 * n + 1),
            160,
            lambda _: 1,
        ),
    ],
    ids=["diagonal strips", "triangles sharing a vertex", "identical squares"],
)
@pytest.mark.xdist_group("timing")
def test_shells_whose_boxes_all_overlap_assemble_in_linear_time(shells, n, parts):
    """Shells whose boxes all overlap, though they meet at most at shared vertices."""

    def run(m: int) -> float:
        polygons, elapsed = _timed([[*r, r[0]] for r in shells(m)], [])
        assert len(polygons) == parts(m)
        return elapsed

    _grows_linearly(run, n)


def _assert_holes_inside_their_shells(polygons: list[list[list[tuple[float, float]]]]) -> None:
    """Each hole lies inside the shell it was given to, checked by an independent library."""
    from shapely.geometry import Polygon

    for shell, *holes in polygons:
        outer = Polygon(shell)
        assert all(outer.contains(Polygon(hole)) for hole in holes)


@pytest.mark.xdist_group("timing")
def test_holes_of_shells_whose_boxes_all_overlap_place_in_linear_time():
    """800 triangles that share a vertex, each around a hole, stay linear."""

    def run(n: int) -> float:
        shells = [[(0, 0), (10, 20 * i), (10, 20 * i + 10), (0, 0)] for i in range(n)]
        holes = [
            [(5, 10 * i + 1), (6, 12 * i + 1), (6, 12 * i + 3), (5, 10 * i + 1)] for i in range(n)
        ]
        scaled = [[(x / 1e4, y / 1e4) for x, y in r] for r in [*shells, *holes]]
        polygons, elapsed = _timed(scaled[:n], scaled[n:])
        assert [len(p) for p in polygons] == [2] * n
        _assert_holes_inside_their_shells(polygons)
        return elapsed

    _grows_linearly(run, 800)


def _nested(rng: random.Random, corner: tuple[int, int], size: int, depth: int, out: list) -> None:
    """Append a square or diamond and, in a grid of cells inside it, more of them."""
    (x, y), h = corner, size // 2
    if rng.random() < 0.6:
        ring = [(x, y), (x + size, y), (x + size, y + size), (x, y + size)]
    else:
        ring = [(x + h, y), (x + size, y + h), (x + h, y + size), (x, y + h)]
    out.append((rng.choice(["outer", "inner"]) if depth else "outer", [*ring, ring[0]]))
    k = rng.choice([1, 2, 2, 3])
    cell = size // k
    margin = rng.choice([0, 0, 1, cell // 8])  # no margin makes the rings touch
    if depth < 4 and cell - 2 * margin >= 4:
        for i in range(k):
            for j in range(k):
                if rng.random() < 0.7:
                    corner = (x + i * cell + margin, y + j * cell + margin)
                    _nested(rng, corner, cell - 2 * margin, depth + 1, out)


def test_enclosing_shells_match_the_smallest_shell_around_each_ring():
    """The sweep's enclosing shell matches the smallest one around each ring's first edge."""
    rng = random.Random(3)
    rings_seen = 0
    for _ in range(300):
        members: list = []
        for _ in range(rng.randint(1, 3)):
            size = rng.choice([16, 32, 64, 81])
            _nested(rng, (rng.randrange(64), rng.randrange(64)), size, 0, members)
        if rng.random() < 0.3:  # triangles that share a vertex, with holes, some touching it
            for i in range(rng.randint(2, 12)):
                members.append(("outer", [(0, 0), (10, 20 * i), (10, 20 * i + 10), (0, 0)]))
                hole = [(5, 10 * i + 1), (6, 12 * i + 1), (6, 12 * i + 3), (5, 10 * i + 1)]
                members.append(
                    ("inner", hole if i % 2 else [(0, 0), (8, 16 * i + 4), (8, 16 * i + 5), (0, 0)])
                )
        rng.shuffle(members)
        outers = [r for role, r in members if role == "outer"]
        inners = [r for role, r in members if role == "inner"]
        polygons = _EvenOdd(outers, inners, 1).polygons()
        shells = [p[0] for p in polygons]
        holes = [h for p in polygons for h in p[1:]]
        around = _enclosing([*shells, *holes], len(shells))
        assert around is not None
        chains = [_Chains(s) for s in shells]
        for ring, got in zip([*shells, *holes], around, strict=True):
            point = (ring[0][0] + ring[1][0], ring[0][1] + ring[1][1])
            holders = [
                s for s, c in enumerate(chains) if shells[s] is not ring and c.contains(point, 2)
            ]
            assert got == min(holders, key=lambda s: abs(_area2(shells[s])), default=None)
        rings_seen += len(shells) + len(holes)
    assert rings_seen > 5000


def test_blocks_match_a_sorted_list_through_splits_and_merges(monkeypatch):
    """Random inserts, deletes, and neighbor queries on `_Blocks` agree with a sorted list."""
    import operator
    import random
    from bisect import bisect_left
    from functools import partial

    from tiny_osm import _index

    monkeypatch.setattr(_index, "_LOAD", 4)
    rng = random.Random(7)
    blocks: _index._Blocks[int] = _index._Blocks()
    plain: list[int] = []
    splits = merges = 0
    for step in range(6000):
        x = rng.randrange(500)
        pos = blocks.find(partial(operator.le, x))
        i = bisect_left(plain, x)
        below, at = plain[i - 1] if i else None, plain[i] if i < len(plain) else None
        assert (blocks.before(pos), next(blocks.walk(pos), None)) == (below, at)
        count = len(blocks.blocks)
        if rng.random() < (0.7 if step < 3000 else 0.3):
            assert blocks.insert(pos, x) == (below, at)
            plain.insert(i, x)
        elif at is not None:
            above = plain[i + 1] if i + 1 < len(plain) else None
            assert blocks.pop(pos) == (below, above)
            del plain[i]
        assert [v for block in blocks.blocks for v in block] == plain
        sizes = [len(block) for block in blocks.blocks]
        assert max(sizes, default=0) <= 8
        assert len(sizes) < 2 or min(sizes) >= 2
        splits += len(sizes) > count
        merges += len(sizes) < count
    assert splits > 100
    assert merges > 100


@pytest.mark.xdist_group("timing")
def test_sweep_line_under_long_parallel_strips_shifts_linearly(monkeypatch):
    """8,192 parallel strips whose 16,384 sloped edges all stay on the sweep line together."""
    from tiny_osm import _index

    bisect_left = _index.bisect_left

    def run(n: int) -> float:
        shifted = 0

        def counted(items: list, x: object, *, key: Callable) -> int:
            # An insert or delete at the bisection point shifts every item past it.
            nonlocal shifted
            i = bisect_left(items, x, key=key)
            shifted += len(items) - i
            return i

        monkeypatch.setattr(_index, "bisect_left", counted)
        s = 1e-5
        shells = [
            [
                (0.0, 2 * i * s),
                (s, (3 * n + 2 * i) * s),
                (s, (3 * n + 2 * i + 1) * s),
                (0.0, (2 * i + 1) * s),
                (0.0, 2 * i * s),
            ]
            for i in range(n)
        ]
        polygons, _ = _timed(shells, [])
        assert len(polygons) == n
        return shifted / 1e6

    _grows_linearly(run, 8192)


def test_inner_rings_by_shells_sharing_a_vertex_place_with_no_containment_test(monkeypatch):
    """800 triangles that share a vertex hold their 800 holes with no ring containment test."""
    from tiny_osm import _fill, _index

    contains = _index._Chains.contains
    calls = 0

    def counted(self: _Chains, point: tuple[int, int], scale: int = 1) -> bool:
        nonlocal calls
        calls += 1
        return contains(self, point, scale)

    monkeypatch.setattr(_index._Chains, "contains", counted)
    n = 800
    shells = [[(0, 0), (10, 20 * i), (10, 20 * i + 10), (0, 0)] for i in range(n)]
    holes = [[(5, 10 * i + 1), (6, 12 * i + 1), (6, 12 * i + 3), (5, 10 * i + 1)] for i in range(n)]
    fill = _fill._EvenOdd(shells, holes, 1)
    assert fill.swept
    assert all(fill.kept)
    polygons = fill.polygons()
    assert [len(p) for p in polygons] == [2] * n
    _assert_holes_inside_their_shells(polygons)
    assert calls == 0


@pytest.mark.xdist_group("timing")
def test_fill_state_of_linked_shells_grows_linearly(monkeypatch):
    """8,000 shells in a strip, each sharing an edge with the next, pass the fill constant state."""
    from tiny_osm import _fill

    faces = _fill._faces

    def run(n: int) -> float:
        sizes: list[int] = []

        def recorded(paths: list, outside: object) -> list:
            for state in [outside, *(s for _, s in paths)]:
                parts = state if isinstance(state, tuple) else ()
                sizes.append(sys.getsizeof(state) + sum(map(sys.getsizeof, parts)))
            return faces(paths, outside)

        monkeypatch.setattr(_fill, "_faces", recorded)
        s = 1e-4
        shells = [
            [(i * s, 0.0), ((i + 1) * s, 0.0), ((i + 1) * s, 1.0), (i * s, 1.0)] for i in range(n)
        ]
        polygons, _ = _timed([[*r, r[0]] for r in shells], [])
        assert len(polygons) == 1
        return sum(sizes) / 1e6

    _grows_linearly(run, 8000)


def test_point_location_memory_tracks_the_edges_on_the_sweep_line(monkeypatch):
    """A comb of 2,000 edges inside 80 nested rings keeps states only for edges on the line."""
    import tracemalloc

    from tiny_osm import _fill, _index

    touching, locate = _index._touching_boxes, _fill._EvenOdd._locate
    peaks: list[int] = []

    def measured(self: _EvenOdd, members: list[int], points: list) -> dict:
        start = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()
        states = locate(self, members, points)
        peaks.append(tracemalloc.get_traced_memory()[1] - start)
        return states

    monkeypatch.setattr(
        _fill, "_touching_boxes", lambda b, *, bounded=False: None if bounded else touching(b)
    )
    monkeypatch.setattr(_fill._EvenOdd, "_locate", measured)

    def peak(depth: int, n: int = 2000) -> int:
        rings = [
            [(-i, -i), (n + i, -i), (n + i, i), (-i, i), (-i, -i)] for i in range(2, depth + 2)
        ]
        rings.append([(0, 0), (n, 0), *[(x, 1) for x in range(n, -1, -1)], (0, 0)])
        peaks.clear()
        tracemalloc.start()
        try:
            fill = _EvenOdd(rings, [], 1)
            assert len(fill.polygons()) == depth // 2 + 1
        finally:
            tracemalloc.stop()
        assert fill.swept
        return max(peaks)

    # Every comb edge holding a state as deep as the nesting would take 3x as much at 80.
    assert peak(80) < 1.5 * peak(20)


@pytest.mark.xdist_group("timing")
def test_snap_rounding_stores_each_pixel_once_per_edge(monkeypatch):
    """Copies of two triangles that cross off the grid keep linear storage, not cubic."""
    from tiny_osm import _fill

    noded = _fill._noded

    def run(n: int) -> float:
        sizes: dict[int, int] = {}

        def recorded(ring: list, r: int, contacts: _fill._Contacts, kept: list) -> list:
            records = [*contacts.splits.values(), *contacts.hot.values()]
            sizes[id(contacts)] = sum(map(len, records))
            return noded(ring, r, contacts, kept)

        monkeypatch.setattr(_fill, "_noded", recorded)
        triangles = [[(0, 0), (10, 0), (0, 10)], [(1, -1), (4, 3), (1, 3)]] * (2 * n + 1)
        polygons, _ = _timed([[(x / 1e7, y / 1e7) for x, y in [*t, t[0]]] for t in triangles], [])
        assert polygons
        return sum(sizes.values()) / 1e4

    _grows_linearly(run, 20)


@pytest.mark.xdist_group("timing")
def test_ring_with_many_spurs_assembles_in_linear_time():
    """A ring of two-point members with a spur at every fourth vertex stays linear."""

    def run(n: int) -> float:
        ring = [(i, 0) for i in range(n)] + [(n - i, 1) for i in range(n)] + [(0, 0)]
        ways = [[(i, 0), (i, -1)] for i in range(0, n, 4)]
        ways += [[a, b] for a, b in pairwise(ring)]
        start = time.perf_counter()
        rings = _assemble_rings(ways)
        elapsed = time.perf_counter() - start
        assert [len(r) for r in rings] == [len(ring)]
        return elapsed

    _grows_linearly(run, 16000)


@pytest.mark.xdist_group("timing")
def test_rings_joined_by_bridges_assemble_in_linear_time():
    """A row of squares, each joined to the next by a path on no ring, stays linear."""

    def run(n: int) -> float:
        ways = []
        for i in range(n):
            x = 3 * i
            ways += [[(x, 0), (x + 1, 0), (x + 1, 1)], [(x + 1, 1), (x, 1), (x, 0)]]
            ways.append([(x + 1, 1), (x + 3, 0)])
        start = time.perf_counter()
        rings = _assemble_rings(ways)
        elapsed = time.perf_counter() - start
        assert len(rings) == n
        return elapsed

    _grows_linearly(run, 8000)


@pytest.mark.xdist_group("timing")
def test_overlapping_and_doubled_paths_cancel_in_linear_time():
    """A row of squares under a path given twice with other vertices, each top doubled."""

    def run(n: int) -> float:
        members = []
        for i in range(n):
            x = 2 * i / 1e3
            square = [(x, 0), (x + 1e-3, 0), (x + 1e-3, 1e-3), (x, 1e-3), (x, 0)]
            members += [_member("outer", square), *[_member("outer", square[2:4])] * 2]
        halves = [(k / 2e3, 0.0) for k in range(4 * n + 1)]
        members += [_member("outer", halves), _member("outer", halves[::-2])]
        rel = {"type": "relation", "id": 1, "tags": {"type": "multipolygon"}, "members": members}
        start = time.perf_counter()
        feature = _relation_to_feature(rel)
        elapsed = time.perf_counter() - start
        assert feature is not None
        assert len(feature["geometry"]["coordinates"]) == n
        return elapsed

    _grows_linearly(run, 4000)


@pytest.mark.xdist_group("timing")
def test_copies_of_paths_through_one_split_point_node_in_linear_time():
    """Copies of a square's edge, half of them with a vertex at its middle, stay linear."""

    def run(n: int) -> float:
        square = [(0, 0), (4, 0), (4, 4), (0, 4), (0, 0)]
        paths = [[(0, 0), (4, 0)], [(0, 0), (2, 0), (4, 0)]] * n
        members = [_member("outer", way, ref=i) for i, way in enumerate([square, *paths])]
        rel = {"type": "relation", "id": 1, "tags": {"type": "multipolygon"}, "members": members}
        start = time.perf_counter()
        feature = _relation_to_feature(rel)
        elapsed = time.perf_counter() - start
        assert feature is not None
        assert _signed_area(feature["geometry"]["coordinates"][0]) == 16
        return elapsed

    _grows_linearly(run, 1600)


def test_huge_ring_with_spurs_needs_no_recursion():
    """200,000 vertices with spurs make a search deeper than Python's recursion limit."""
    n = 100_000
    ring = [(i, 0) for i in range(n)] + [(n - i, 1) for i in range(n)] + [(0, 0)]
    ways = [[(i, 0), (i, -1)] for i in range(1, n, 2)]
    ways += [ring[i : i + 3] for i in range(0, len(ring) - 1, 2)]
    assert n > sys.getrecursionlimit()
    assert [len(r) for r in _assemble_rings(ways)] == [len(ring)]


def test_dropped_stitching_material_is_logged_with_its_relation_and_role(caplog, monkeypatch):
    import logging

    from tiny_osm._logging import logger

    monkeypatch.setattr(logger, "propagate", True)
    shell = [(0, 0), (6, 0), (6, 6), (0, 6), (0, 0)]
    members = [
        _member("outer", shell),
        _member("outer", [(0, 0), (-1, -1)], ref=1),
        _member("inner", [(2, 1), (1, 1), (1, 2), (2, 2)], ref=2),
        _member("inner", [(2, 1), (2, 2)], ref=3),
        _member("inner", [(2, 1), (3, 1), (3, 2), (2, 2)], ref=4),
    ]
    rel = {"type": "relation", "id": 7, "tags": {"type": "multipolygon"}, "members": members}
    with caplog.at_level(logging.DEBUG, logger="tiny_osm"):
        assert _relation_to_feature(rel) is not None
    messages = [rec.message for rec in caplog.records]
    assert "relation 7: dropped outer paths on no ring: 1" in messages
    assert "relation 7: dropped an open inner path of 4 points" in messages


def test_open_walk_logs_only_the_points_it_drops(caplog, monkeypatch):
    """A walk that passes a triangle on its way keeps the triangle and drops three points."""
    import logging

    from tiny_osm._logging import logger

    monkeypatch.setattr(logger, "propagate", True)
    a, b = (0, 0), (4, 0)
    paths = [[a, (2, -2), b], [a, b], [a, (2, 2), b], [b, (5, 0), (5, 1), b]]
    with caplog.at_level(logging.DEBUG, logger="tiny_osm"):
        rings = _assemble_rings(paths, 7)
    assert [len(r) for r in rings] == [4, 4]
    messages = [rec.message for rec in caplog.records]
    assert set(messages) == {"relation 7: dropped an open outer path of 3 points"}


# ---------------------------------------------------------------------------
# Antimeridian: RFC 7946 section 3.1.9
# ---------------------------------------------------------------------------


def _parts_west_or_east(geometry: dict) -> list:
    """The parts, each checked to lie in [-180, 180] with no edge across the antimeridian."""
    multi = geometry["type"].startswith("Multi")
    parts = geometry["coordinates"] if multi else [geometry["coordinates"]]
    lines = [r for part in parts for r in part] if geometry["type"].endswith("Polygon") else parts
    for line in lines:
        assert all(-180 <= x <= 180 for x, _ in line)
        assert all(abs(q[0] - p[0]) <= 180 for p, q in pairwise(line)), line
    return parts


def test_way_jumping_across_the_antimeridian_is_cut_there():
    way = _way((179.9, 0.0), (-179.9, 0.2), (-179.8, 0.2))
    feature = _way_to_feature({**way, "nodes": [1, 2, 3]}, node_ids=True)
    assert feature is not None
    # The cut adds coordinates that no node holds.
    assert "osm_nodes" not in feature["properties"]
    assert feature["geometry"] == {
        "type": "MultiLineString",
        "coordinates": [
            [[179.9, 0.0], [180.0, 0.1]],
            [[-180.0, 0.1], [-179.9, 0.2], [-179.8, 0.2]],
        ],
    }


@pytest.mark.parametrize(
    "ring",
    [
        [(179.9, 0.0), (-179.9, 0.0), (-179.9, 1.0), (179.9, 1.0), (179.9, 0.0)],
        [(179.9, 0.0), (179.95, 0.5), (-179.9, 0.0), (-179.9, 1.0), (179.9, 1.0), (179.9, 0.0)],
    ],
    ids=["box", "notched"],
)
def test_area_way_jumping_across_the_antimeridian_is_cut_there(ring):
    """A one-degree-high box 0.2 degrees wide, or one with a notch 0.05 square degrees across."""
    from shapely.geometry import shape

    feature = _way_to_feature(_way(*ring, tags={"natural": "water"}))
    assert feature is not None
    geometry = feature["geometry"]
    assert geometry["type"] == "MultiPolygon"
    _parts_west_or_east(geometry)
    want = 0.2 if len(ring) == 5 else 0.15
    assert shape(geometry).is_valid
    assert shape(geometry).area == pytest.approx(want)


def test_relation_jumping_across_the_antimeridian_is_cut_there():
    """An outer box of two ways, one jumping, and a hole jumping, 0.18 square degrees."""
    from shapely.geometry import shape

    west, east = [(179.9, 1.0), (179.9, 0.0), (-179.9, 0.0)], [(-179.9, 0.0), (-179.9, 1.0)]
    top = [(-179.9, 1.0), (179.9, 1.0)]
    hole = [(179.95, 0.4), (-179.95, 0.4), (-179.95, 0.6), (179.95, 0.6), (179.95, 0.4)]
    relation = {
        "type": "relation",
        "id": 1,
        "tags": {"type": "multipolygon"},
        "members": [
            _member("outer", west),
            _member("outer", east, ref=1),
            _member("outer", top, ref=2),
            _member("inner", hole, ref=3),
        ],
    }
    feature = _relation_to_feature(relation)
    assert feature is not None
    geometry = feature["geometry"]
    assert geometry["type"] == "MultiPolygon"
    assert len(_parts_west_or_east(geometry)) == 2
    assert shape(geometry).is_valid
    assert shape(geometry).area == pytest.approx(0.2 - 0.02)


@pytest.mark.parametrize(
    ("far", "area"),
    [
        ([[(-1.0, 2.0), (0.0, 2.0), (0.0, 3.0), (-1.0, 3.0), (-1.0, 2.0)]], 3),
        ([[(-1.0, 2.0), (1.0, 2.0), (1.0, 3.0), (-1.0, 3.0)], [(-1.0, 3.0), (-1.0, 2.0)]], 4),
    ],
    ids=["west of 0", "across 0 in two ways"],
)
def test_relation_ring_far_from_the_antimeridian_keeps_its_place(far, area):
    """A one-degree-high box 2 degrees wide that jumps across the antimeridian, and a far box."""
    from shapely.geometry import shape

    jumping = [(179.0, 0.0), (-179.0, 0.0), (-179.0, 1.0), (179.0, 1.0), (179.0, 0.0)]
    relation = {
        "type": "relation",
        "id": 1,
        "tags": {"type": "multipolygon"},
        "members": [
            _member("outer", jumping),
            *(_member("outer", way, ref=k) for k, way in enumerate(far, 1)),
        ],
    }
    feature = _relation_to_feature(relation)
    assert feature is not None
    geometry = feature["geometry"]
    assert len(_parts_west_or_east(geometry)) == 3
    assert shape(geometry).is_valid
    assert shape(geometry).area == pytest.approx(area)


_JUMPING_BOX = [(178.0, 0.0), (-176.0, 0.0), (-176.0, 4.0), (178.0, 4.0), (178.0, 0.0)]
_BOX_IN_IT = [(-179.0, 1.0), (-178.0, 1.0), (-178.0, 3.0), (-179.0, 3.0), (-179.0, 1.0)]
_DOUBLED = [(-179.0, 1.0), (0.5, 1.0)]
_THIN_JUMPING_BOX = [(179.0, 0.0), (-179.0, 0.0), (-179.0, 1.0), (179.0, 1.0), (179.0, 0.0)]
_ROUND_THE_WORLD = [(-179.0, 6.0), (0.0, 6.0), (179.0, 6.0)]


@pytest.mark.parametrize(
    ("members", "area", "parts"),
    [
        (
            [
                ("outer", [(179.0, 0.0), (-179.0, 0.0), (-179.0, 1.0), (179.0, 1.0), (179.0, 0.0)]),
                ("outer", [(-3.0, 2.0), (3.0, 2.0), (3.0, 6.0), (-3.0, 6.0), (-3.0, 2.0)]),
                ("inner", [(-2.0, 3.0), (-1.0, 3.0), (-1.0, 5.0), (-2.0, 5.0), (-2.0, 3.0)]),
            ],
            24,
            3,
        ),
        *(
            ([("outer", _JUMPING_BOX), ("inner", inner), (role, _DOUBLED), (role, _DOUBLED)], 22, 2)
            for role in ("inner", "outer")
            for inner in (_BOX_IN_IT, [*_BOX_IN_IT[1:], _BOX_IN_IT[1]])
        ),
        *(
            (
                [("outer", _THIN_JUMPING_BOX), (role, _ROUND_THE_WORLD), (role, _ROUND_THE_WORLD)],
                2,
                2,
            )
            for role in ("inner", "outer")
        ),
        (
            [
                ("outer", _THIN_JUMPING_BOX),
                ("inner", [*_ROUND_THE_WORLD, *_ROUND_THE_WORLD[-2::-1]]),
            ],
            2,
            2,
        ),
        (
            [
                ("outer", [(-10.0, 0.0), (100.0, 0.0), (-170.0, 0.0), (-170.0, 1.0)]),
                ("outer", [(-170.0, 1.0), (100.0, 1.0), (-10.0, 1.0), (-10.0, 0.0)]),
            ],
            200,
            2,
        ),
    ],
    ids=[
        "hole far west of a straddling shell",
        "doubled inner path",
        "doubled inner path, hole rotated",
        "doubled outer path",
        "doubled outer path, hole rotated",
        "doubled inner path round the world",
        "doubled outer path round the world",
        "path round the world and back",
        "strip across 0 and the antimeridian",
    ],
)
def test_relation_cut_meridian_lies_in_a_gap_of_every_edge(members, area, parts):
    """Each relation jumps across the antimeridian; the rest of it keeps its place."""
    from shapely.geometry import shape

    relation = {
        "type": "relation",
        "id": 1,
        "tags": {"type": "multipolygon"},
        "members": [_member(role, way, ref=k) for k, (role, way) in enumerate(members)],
    }
    feature = _relation_to_feature(relation)
    assert feature is not None
    geometry = feature["geometry"]
    assert len(_parts_west_or_east(geometry)) == parts
    assert shape(geometry).is_valid
    assert shape(geometry).area == pytest.approx(area)


def test_relation_whose_edges_span_every_longitude_stays_uncut():
    """Edges span 0 to 170, the jump to -170, then -170 to 0: no gap is left for a cut."""
    ring = [(0.0, 0.0), (170.0, 0.0), (-170.0, 0.0), (-10.0, 1.0), (0.0, 1.0), (0.0, 0.0)]
    relation = {
        "type": "relation",
        "id": 1,
        "tags": {"type": "multipolygon"},
        "members": [_member("outer", ring)],
    }
    feature = _relation_to_feature(relation)
    assert feature is not None
    coords = feature["geometry"]["coordinates"]
    assert feature["geometry"]["type"] == "Polygon"
    assert all(abs(x) != 180 for r in coords for x, _ in r)


def test_area_way_left_uncut_keeps_its_node_ids():
    """Its edges span every longitude, so the way stays as given and its nodes still match."""
    way = _way(
        (-120.0, 81.0), (0.0, 80.0), (120.0, 80.0), (-120.0, 81.0), tags={"natural": "water"}
    )
    feature = _way_to_feature({**way, "nodes": [11, 12, 13, 11]}, node_ids=True)
    assert feature is not None
    assert feature["geometry"]["type"] == "Polygon"
    at = {11: [-120.0, 81.0], 12: [0.0, 80.0], 13: [120.0, 80.0]}
    ring = feature["geometry"]["coordinates"][0]
    assert [at[n] for n in feature["properties"]["osm_nodes"]] == ring


@pytest.mark.parametrize("tags", [{}, {"natural": "water"}], ids=["line", "area"])
def test_way_with_node_ids_reads_its_coordinates_once(monkeypatch, tags):
    """A way with no jump pays for one pass over its points and one jump check."""
    from tiny_osm import _geojson

    calls = {"_coords_from_geometry": 0, "_jumps": 0}

    def count(name: str) -> Callable:
        original = getattr(_geojson, name)

        def counted(*args):
            calls[name] += 1
            return original(*args)

        return counted

    for name in calls:
        monkeypatch.setattr(_geojson, name, count(name))
    way = _way((0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 0.0), tags=tags)
    feature = _way_to_feature({**way, "nodes": [1, 2, 3, 1]}, node_ids=True)
    assert feature is not None
    assert feature["properties"]["osm_nodes"] == [1, 2, 3, 1]
    assert calls == {"_coords_from_geometry": 1, "_jumps": 1}


@pytest.mark.parametrize("reverse", [False, True], ids=["eastward", "westward"])
def test_line_and_area_cut_round_the_crossing_alike(reverse):
    """The edge crosses at latitude 6.5e-7, which rounds half up in either direction."""
    edge = [(179.0, 0.0000001), (-179.0, 0.0000012)]
    line = _way_to_feature(_way(*(edge[::-1] if reverse else edge)))
    ring = [*edge, (-179.0, 1.0), (179.0, 1.0), edge[0]]
    area = _way_to_feature(_way(*(ring[::-1] if reverse else ring), tags={"natural": "water"}))
    assert line is not None
    assert area is not None
    crossing = [
        lat for part in line["geometry"]["coordinates"] for lon, lat in part if abs(lon) == 180
    ]
    assert crossing == [0.0000007, 0.0000007]
    vertices = {tuple(p) for part in area["geometry"]["coordinates"] for r in part for p in r}
    assert {(180.0, 0.0000007), (-180.0, 0.0000007)} <= vertices


def test_relation_split_on_the_antimeridian_keeps_its_rings():
    """OSM splits a feature at +/-180 with nodes on the meridian, which needs no cut."""
    west = [(179.9, 0.0), (180.0, 0.0), (180.0, 1.0), (179.9, 1.0), (179.9, 0.0)]
    east = [(-180.0, 0.0), (-179.9, 0.0), (-179.9, 1.0), (-180.0, 1.0), (-180.0, 0.0)]
    relation = {
        "type": "boundary",
        "id": 1,
        "tags": {"type": "boundary"},
        "members": [_member("outer", west), _member("outer", east, ref=1)],
    }
    feature = _relation_to_feature(relation)
    assert feature is not None
    assert feature["geometry"] == {
        "type": "MultiPolygon",
        "coordinates": [[[list(p) for p in east]], [[list(p) for p in west]]],
    }
