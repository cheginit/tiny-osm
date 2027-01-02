"""Tests for tiny_osm._query."""

from __future__ import annotations

import datetime as dt
import math

import pytest

import tiny_osm
from tiny_osm._query import (
    _MAX_QUERY_AREA_M2,
    _bbox_size_m,
    build_overpass_query,
    overpass_date,
    subdivide_bbox,
    validate_bbox,
)


class TestValidateBbox:
    def test_valid_bbox_passes(self):
        validate_bbox(-97.75, 30.25, -97.70, 30.30)  # no exception

    def test_left_ge_right_raises(self):
        with pytest.raises(tiny_osm.ValidationError, match="left"):
            validate_bbox(-97.70, 30.25, -97.75, 30.30)

    @pytest.mark.parametrize(
        ("bbox", "match"),
        [
            ((math.nan, 30.25, -97.70, 30.30), "finite"),
            ((-97.75, 30.25, math.inf, 30.30), "finite"),
            ((30.25, -97.75, 30.30, -97.70), "latitude"),  # lat and lon swapped
            ((500_000.0, 3_300_000.0, 505_000.0, 3_305_000.0), "longitude"),  # UTM meters
        ],
    )
    def test_bbox_outside_wgs84_raises(self, bbox, match):
        with pytest.raises(tiny_osm.ValidationError, match=match):
            validate_bbox(*bbox)

    def test_whole_world_passes(self):
        validate_bbox(-180.0, -90.0, 180.0, 90.0)

    def test_bottom_ge_top_raises(self):
        with pytest.raises(tiny_osm.ValidationError, match="bottom"):
            validate_bbox(-97.75, 30.30, -97.70, 30.25)


class TestBboxSizeM:
    def test_small_box(self):
        width, height = _bbox_size_m(-97.75, 30.25, -97.70, 30.30)
        # ~25 km² for this box, sanity check range
        assert 1e7 < width * height < 1e9

    def test_symmetry(self):
        w1, h1 = _bbox_size_m(-97.75, 30.25, -97.70, 30.30)
        w2, h2 = _bbox_size_m(-97.70, 30.25, -97.75, 30.30)
        assert abs(w1 * h1 - w2 * h2) < 1.0


class TestSubdivideBbox:
    def test_small_bbox_no_split(self):
        tiles = subdivide_bbox(-97.75, 30.25, -97.70, 30.30)
        assert len(tiles) == 1
        assert tiles[0] == (-97.75, 30.25, -97.70, 30.30)

    def test_large_bbox_splits_into_a_grid(self):
        # 10deg x 10deg box -- well over 2500 km2
        tiles = subdivide_bbox(-100.0, 25.0, -90.0, 35.0)
        lefts = sorted({t[0] for t in tiles})
        bottoms = sorted({t[1] for t in tiles})
        nx, ny = len(lefts), len(bottoms)
        assert len(tiles) == nx * ny > 1
        # The tiles form an nx by ny grid that covers the box with no gap or overlap.
        assert lefts[0] == -100.0
        assert max(t[2] for t in tiles) == -90.0
        assert bottoms[0] == 25.0
        assert max(t[3] for t in tiles) == 35.0
        xs = [*lefts, max(t[2] for t in tiles)]
        ys = [*bottoms, max(t[3] for t in tiles)]
        grid = {(xs[i], ys[j], xs[i + 1], ys[j + 1]) for i in range(nx) for j in range(ny)}
        assert set(tiles) == grid
        assert all(edge == round(edge, 6) for tile in tiles for edge in tile)

    @pytest.mark.parametrize(
        ("share", "count"), [(1.0004, 2), (2.5, 3), (3, 3), (4.0004, 5), (9.5, 10), (16, 16)]
    )
    def test_box_splits_into_the_fewest_tiles(self, share, count):
        """A box *share* times the cap needs ceil(share) tiles, and gets no more."""
        side = math.sqrt(share * _MAX_QUERY_AREA_M2) / 111_320.0
        assert len(subdivide_bbox(0.0, 0.0, side, side)) == count

    def test_tiles_are_the_squarest_of_the_fewest(self):
        """450 tiles of a 10 by 10 degree box come as 18 by 25, not one row of slivers."""
        tiles = subdivide_bbox(-100.0, 25.0, -90.0, 35.0)
        assert (len({t[0] for t in tiles}), len({t[1] for t in tiles})) == (18, 25)

    @pytest.mark.parametrize("bbox", [(0.0, 0.0, 2.0, 60.0), (10.0, -70.0, 12.0, 5.0)])
    def test_every_tile_within_the_area_cap(self, bbox):
        radius = 111_320.0 * 180 / math.pi  # sphere matching the 111,320 m degree

        def sphere_area(left, bottom, right, top):
            lat = math.sin(math.radians(top)) - math.sin(math.radians(bottom))
            return radius**2 * math.radians(right - left) * lat

        assert max(sphere_area(*t) for t in subdivide_bbox(*bbox)) <= _MAX_QUERY_AREA_M2

    def test_tiles_end_on_the_bbox_edges(self):
        tiles = subdivide_bbox(-180.0, -60.0, 180.0, 60.0)
        assert max(t[2] for t in tiles) == 180.0
        assert max(t[3] for t in tiles) == 60.0


class TestBuildOverpassQuery:
    def test_query_format(self):
        q = build_overpass_query(-97.75, 30.25, -97.70, 30.30, ['["highway"]'])
        assert "[out:json]" in q
        assert "[maxsize:" not in q
        assert "30.25,-97.75,30.3,-97.7" in q
        assert '["highway"]' in q
        assert "way" in q
        assert "relation" in q
        assert q.endswith("out geom;")
        assert ">;" not in q

    def test_nodes_only_on_request(self):
        q = build_overpass_query(-97.75, 30.25, -97.70, 30.30, ['["highway"]'])
        assert "node[" not in q
        q = build_overpass_query(-97.75, 30.25, -97.70, 30.30, ['["a"]'], include_nodes=True)
        bbox = "(30.25,-97.75,30.3,-97.7);"
        assert f'(node["a"]{bbox})->.n;(way["a"]{bbox})->.w;(relation["a"]{bbox})->.r;' in q
        assert q.endswith(".n out geom;.w out tags geom;.r out geom;")

    @pytest.mark.parametrize(("node_ids", "way_out"), [(False, "tags geom"), (True, "geom")])
    def test_ways_list_node_ids_only_on_request(self, node_ids, way_out):
        """``out tags`` drops a way's node ids; relations keep ``out geom`` for their members."""
        q = build_overpass_query(0, 0, 1, 1, ['["a"]'], node_ids=node_ids)
        assert q.endswith(f".w out {way_out};.r out geom;")


class TestOverpassDate:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("2015-01-01", "2015-01-01T00:00:00Z"),
            ("2015-01-01T12:30:05Z", "2015-01-01T12:30:05Z"),
            ("2015-01-01T12:30:05.9+02:00", "2015-01-01T10:30:05Z"),
            (dt.date(2015, 1, 1), "2015-01-01T00:00:00Z"),
            (dt.datetime(2015, 1, 1, 6), "2015-01-01T06:00:00Z"),
        ],
    )
    def test_formats_utc(self, value, expected):
        assert overpass_date(value) == expected

    @pytest.mark.parametrize(
        ("value", "match"),
        [
            ("01/02/2015", "ISO 8601"),
            (20150101, "string, date, or datetime"),
            ("2012-09-12T06:54:59Z", "between"),
            (dt.datetime.now(dt.UTC) + dt.timedelta(days=1), "between"),
        ],
    )
    def test_bad_date_raises(self, value, match):
        with pytest.raises(tiny_osm.ValidationError, match=match):
            overpass_date(value)

    def test_date_setting_in_query(self):
        q = build_overpass_query(0, 0, 1, 1, ['["a"]'], date="2015-01-01T00:00:00Z")
        assert q.startswith('[out:json][timeout:180][date:"2015-01-01T00:00:00Z"];')


def test_validation_error_is_a_value_error():
    assert issubclass(tiny_osm.ValidationError, ValueError)
