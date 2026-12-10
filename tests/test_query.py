"""Tests for tiny_osm._query."""

from __future__ import annotations

import pytest

import tiny_osm
from tiny_osm._query import (
    _bbox_area_m2,
    build_overpass_query,
    subdivide_bbox,
    validate_bbox,
)


class TestValidateBbox:
    def test_valid_bbox_passes(self):
        validate_bbox(-97.75, 30.25, -97.70, 30.30)  # no exception

    def test_left_ge_right_raises(self):
        with pytest.raises(tiny_osm.ValidationError, match="left"):
            validate_bbox(-97.70, 30.25, -97.75, 30.30)

    def test_bottom_ge_top_raises(self):
        with pytest.raises(tiny_osm.ValidationError, match="bottom"):
            validate_bbox(-97.75, 30.30, -97.70, 30.25)


class TestBboxAreaM2:
    def test_small_box(self):
        area = _bbox_area_m2(-97.75, 30.25, -97.70, 30.30)
        # ~25 km² for this box, sanity check range
        assert 1e7 < area < 1e9

    def test_symmetry(self):
        a1 = _bbox_area_m2(-97.75, 30.25, -97.70, 30.30)
        a2 = _bbox_area_m2(-97.70, 30.25, -97.75, 30.30)
        assert abs(a1 - a2) < 1.0


class TestSubdivideBbox:
    def test_small_bbox_no_split(self):
        tiles = subdivide_bbox(-97.75, 30.25, -97.70, 30.30)
        assert len(tiles) == 1
        assert tiles[0] == (-97.75, 30.25, -97.70, 30.30)

    def test_large_bbox_splits(self):
        # 10deg x 10deg box -- well over 2500 km2
        tiles = subdivide_bbox(-100.0, 25.0, -90.0, 35.0)
        assert len(tiles) > 1
        # All tiles together should cover the original extent
        all_lefts = [t[0] for t in tiles]
        all_tops = [t[3] for t in tiles]
        assert min(all_lefts) == pytest.approx(-100.0)
        assert max(all_tops) == pytest.approx(35.0)


class TestBuildOverpassQuery:
    def test_query_format(self):
        q = build_overpass_query(-97.75, 30.25, -97.70, 30.30, '["highway"]')
        assert "[out:json]" in q
        assert "[maxsize:" not in q
        assert "30.25,-97.75,30.3,-97.7" in q
        assert '["highway"]' in q
        assert "way" in q
        assert "relation" in q
        assert q.endswith("out geom;")
        assert ">;" not in q


def test_validation_error_is_a_value_error():
    assert issubclass(tiny_osm.ValidationError, ValueError)
