"""Tests for tiny_osm.fetch."""

from __future__ import annotations

import gc
import types
import typing
from unittest.mock import patch
from urllib.parse import parse_qs

import httpx2
import numpy as np
import pytest

import tiny_osm
from tiny_osm._geojson import elements_to_features
from tiny_osm._transport import resolve_servers

_MIRROR = "https://overpass-api.de/api/interpreter"
_MIRROR_B = "https://overpass.example.org/api/interpreter"


class TestQueryOsmByBbox:
    def test_invalid_bbox_left_ge_right_raises(self):
        with pytest.raises(tiny_osm.ValidationError, match="left"):
            tiny_osm.fetch(-97.70, 30.25, -97.75, 30.30, tiny_osm.OSMFilters.HIGHWAY)

    def test_invalid_bbox_bottom_ge_top_raises(self):
        with pytest.raises(tiny_osm.ValidationError, match="bottom"):
            tiny_osm.fetch(-97.75, 30.30, -97.70, 30.25, tiny_osm.OSMFilters.HIGHWAY)

    @pytest.mark.parametrize(
        ("kind", "sent"),
        [
            (float, "30.25,-97.7431,30.3,-97.701234"),
            (np.float32, "30.25,-97.743103,30.299999,-97.701233"),
        ],
    )
    def test_bbox_is_rounded_to_six_decimals(self, kind, sent):
        bbox = [kind(v) for v in (-97.74310000012345, 30.25, -97.70123449999999, 30.3)]
        queries: list[str] = []

        def handler(req: httpx2.Request) -> httpx2.Response:
            queries.append(parse_qs(req.content.decode())["data"][0])
            return httpx2.Response(200, json={"elements": []})

        client = httpx2.Client(transport=httpx2.MockTransport(handler))
        with patch.dict("tiny_osm._transport._CLIENTS", {_MIRROR: client}):
            tiny_osm.fetch(*bbox, '["highway"]', servers=[_MIRROR])
        assert len(queries) == 1
        assert f'way["highway"]({sent});' in queries[0]

    def test_overture_gets_the_rounded_bbox(self):
        with patch("tiny_osm._overture.fetch") as overture:
            tiny_osm.fetch(
                -97.74310000012345,
                30.25,
                -97.7,
                30.3,
                tiny_osm.OSMFilters.HIGHWAY,
                source="overturemaps",
            )
        assert overture.call_args.args[0] == (-97.7431, 30.25, -97.7, 30.3)

    def test_box_that_rounds_to_nothing_raises(self):
        with pytest.raises(tiny_osm.ValidationError, match="left"):
            tiny_osm.fetch(-97.7500001, 30.25, -97.7499999, 30.30, tiny_osm.OSMFilters.HIGHWAY)

    @pytest.mark.network
    def test_fetch_streets(self, osm_streets_result):
        assert isinstance(osm_streets_result, dict)
        assert osm_streets_result["type"] == "FeatureCollection"
        features = osm_streets_result["features"]
        assert len(features) > 0
        # Streets are ways, so they come back mostly as LineStrings (a closed area-like
        # highway, such as an elevator, as a Polygon); nodes need include_nodes=True
        geom_types = {f["geometry"]["type"] for f in features}
        assert "LineString" in geom_types
        # Every feature carries osm_type and osm_id in properties
        assert all("osm_type" in f["properties"] for f in features)

    @pytest.mark.network
    def test_fetch_rivers(self, osm_rivers_result):
        assert isinstance(osm_rivers_result, dict)
        assert osm_rivers_result["type"] == "FeatureCollection"
        assert len(osm_rivers_result["features"]) > 0


class TestServers:
    _BBOX = (-97.75, 30.25, -97.70, 30.30)

    def _fetch_hits(self, **kwargs) -> list[str]:
        """Run ``fetch`` against mocked mirrors and return the URLs it posted to."""
        hits: list[str] = []

        def handler(req: httpx2.Request) -> httpx2.Response:
            hits.append(str(req.url))
            return httpx2.Response(200, json={"elements": []})

        clients = {
            u: httpx2.Client(transport=httpx2.MockTransport(handler)) for u in (_MIRROR, _MIRROR_B)
        }
        with patch.dict("tiny_osm._transport._CLIENTS", clients):
            fc = tiny_osm.fetch(*self._BBOX, '["highway"]', **kwargs)
        assert fc["type"] == "FeatureCollection"
        return hits

    def test_fetch_uses_servers_argument(self, monkeypatch):
        monkeypatch.delenv("TINY_OSM_SERVERS", raising=False)
        assert self._fetch_hits(servers=[_MIRROR_B]) == [_MIRROR_B]

    def test_fetch_uses_env_variable(self, monkeypatch):
        monkeypatch.setenv("TINY_OSM_SERVERS", f" {_MIRROR_B} ,")
        assert self._fetch_hits() == [_MIRROR_B]

    def test_argument_overrides_env(self, monkeypatch):
        monkeypatch.setenv("TINY_OSM_SERVERS", _MIRROR)
        assert resolve_servers([_MIRROR_B]) == [_MIRROR_B]

    def test_default_without_env(self, monkeypatch):
        monkeypatch.delenv("TINY_OSM_SERVERS", raising=False)
        assert resolve_servers(None)[0] == _MIRROR

    def test_single_string_is_one_server(self):
        assert resolve_servers(_MIRROR_B) == [_MIRROR_B]

    @pytest.mark.parametrize("server", ["overpass-api.de/api/interpreter", "ftp://x/interpreter"])
    def test_server_without_http_scheme_raises(self, server):
        with pytest.raises(tiny_osm.ValidationError, match="http"):
            resolve_servers([server])

    def test_duplicate_servers_are_dropped(self):
        assert resolve_servers([_MIRROR_B, _MIRROR, _MIRROR_B]) == [_MIRROR_B, _MIRROR]

    @pytest.mark.parametrize(
        "server",
        [
            "https://[::1/interpreter",
            "https://overpass.example.org:abc/api/interpreter",
            "https://:443/api/interpreter",
            "https://overpass.example.org:99999/api/interpreter",
        ],
    )
    def test_malformed_server_raises_validation_error(self, server):
        with pytest.raises(tiny_osm.ValidationError, match="server"):
            resolve_servers([server, _MIRROR])

    def test_equivalent_server_spellings_are_one_server(self):
        upper = "https://OVERPASS.example.org:443/api/interpreter"
        assert resolve_servers([_MIRROR_B, upper]) == [_MIRROR_B]

    def test_empty_servers_raises(self):
        with pytest.raises(tiny_osm.ValidationError, match="at least one"):
            tiny_osm.fetch(*self._BBOX, '["highway"]', servers=[])


class TestFetchAcrossTiles:
    # About 2 x 2 degrees at 30 N: well over the 2,500 km2 tile cap.
    _BBOX = (-98.0, 30.0, -96.0, 32.0)

    def _clients(self, handler):
        return patch.dict(
            "tiny_osm._transport._CLIENTS",
            {_MIRROR: httpx2.Client(transport=httpx2.MockTransport(handler))},
        )

    def test_way_in_several_tiles_is_returned_once(self):
        way = {
            "type": "way",
            "id": 7,
            "tags": {"highway": "primary"},
            "geometry": [{"lat": 31.0, "lon": -97.0}, {"lat": 31.1, "lon": -97.1}],
        }
        posts: list[bytes] = []

        def handler(req: httpx2.Request) -> httpx2.Response:
            posts.append(req.content)
            return httpx2.Response(200, json={"elements": [way]})

        with self._clients(handler):
            fc = tiny_osm.fetch(*self._BBOX, '["highway"]', servers=[_MIRROR])
        assert len(posts) > 1
        assert len(set(posts)) == len(posts)
        assert [f["id"] for f in fc["features"]] == ["way/7"]

    def test_include_nodes_returns_points(self):
        node = {"type": "node", "id": 3, "lat": 31.0, "lon": -97.0, "tags": {"amenity": "cafe"}}
        posts: list[str] = []

        def handler(req: httpx2.Request) -> httpx2.Response:
            posts.append(req.content.decode())
            return httpx2.Response(200, json={"elements": [node]})

        with self._clients(handler):
            fc = tiny_osm.fetch(
                -97.01, 30.99, -96.99, 31.01, '["amenity"]', servers=[_MIRROR], include_nodes=True
            )
        assert "node%5B" in posts[0]
        assert fc["features"][0]["geometry"] == {"type": "Point", "coordinates": [-97.0, 31.0]}

    def test_filter_tuple_is_one_query_per_tile(self):
        ring = [(-97.0, 31.0), (-96.999, 31.0), (-96.999, 31.001), (-97.0, 31.0)]
        geometry = [{"lon": x, "lat": y} for x, y in ring]
        water = {"type": "way", "id": 1, "tags": {"natural": "water"}, "geometry": geometry}
        queries: list[str] = []

        def handler(req: httpx2.Request) -> httpx2.Response:
            queries.append(parse_qs(req.content.decode())["data"][0])
            return httpx2.Response(200, json={"elements": [water]})

        filters = tiny_osm.OSMFilters.WATER_BODY
        with self._clients(handler):
            fc = tiny_osm.fetch(
                -97.01, 30.99, -96.99, 31.01, filters, servers=[_MIRROR], date="2024-01-01"
            )
            tiny_osm.fetch(
                -97.01, 30.99, -96.99, 31.01, [*filters[::-1], filters[0]], servers=[_MIRROR]
            )
        assert len(queries) == 2
        assert all(f"way{f}(" in queries[0] and f"relation{f}(" in queries[0] for f in filters)
        assert '[date:"2024-01-01T00:00:00Z"]' in queries[0]
        # The same filters in another order, or repeated, make the same query.
        assert queries[1] == queries[0].replace('[date:"2024-01-01T00:00:00Z"]', "")
        assert [f["id"] for f in fc["features"]] == ["way/1"]
        assert fc["features"][0]["geometry"]["type"] == "Polygon"

    @pytest.mark.parametrize("node_ids", [False, True])
    def test_include_node_ids_lists_way_nodes(self, node_ids):
        geometry = [{"lat": 31.0, "lon": -97.0}, {"lat": 31.001, "lon": -97.0}]
        way = {"type": "way", "id": 7, "nodes": [11, 12], "tags": {}, "geometry": geometry}
        member = {"type": "way", "ref": 8, "role": "outer"}
        ring = [(-97.0, 31.0), (-96.999, 31.0), (-96.999, 31.001), (-97.0, 31.0)]
        member["geometry"] = [{"lon": x, "lat": y} for x, y in ring]
        relation = {
            "type": "relation",
            "id": 9,
            "tags": {"type": "multipolygon", "natural": "water"},
            "members": [member],
        }

        queries: list[str] = []

        def handler(req: httpx2.Request) -> httpx2.Response:
            queries.append(parse_qs(req.content.decode())["data"][0])
            return httpx2.Response(200, json={"elements": [way, relation]})

        with self._clients(handler):
            fc = tiny_osm.fetch(
                -97.01,
                30.99,
                -96.99,
                31.01,
                '["highway"]',
                servers=[_MIRROR],
                include_node_ids=node_ids,
            )
        # Ways send their node ids only when asked; relations always keep their members.
        way_out = ".w out geom;" if node_ids else ".w out tags geom;"
        assert queries == [queries[0]]
        assert queries[0].endswith(f"{way_out}.r out geom;")
        way_props, relation_props = (f["properties"] for f in fc["features"])
        assert way_props.get("osm_nodes") == ([11, 12] if node_ids else None)
        assert "osm_nodes" not in relation_props

    @pytest.mark.parametrize("clockwise", [False, True])
    def test_node_ids_follow_a_rewound_polygon(self, clockwise):
        square = [(-97.0, 31.0), (-96.999, 31.0), (-96.999, 31.001), (-97.0, 31.001)]
        closed = [*square, square[0]]
        ring = closed[::-1] if clockwise else closed
        ids = [10, 11, 12, 13, 10]
        geometry = [{"lon": x, "lat": y} for x, y in ring]
        way = {
            "type": "way",
            "id": 5,
            "nodes": ids,
            "tags": {"building": "yes"},
            "geometry": geometry,
        }

        with self._clients(lambda _req: httpx2.Response(200, json={"elements": [way]})):
            fc = tiny_osm.fetch(
                -97.01,
                30.99,
                -96.99,
                31.01,
                '["building"]',
                servers=[_MIRROR],
                include_node_ids=True,
            )
        (feature,) = fc["features"]
        by_id = dict(zip(ids, ring, strict=True))
        coords = feature["geometry"]["coordinates"][0]
        assert [tuple(c) for c in coords] == [by_id[n] for n in feature["properties"]["osm_nodes"]]

    @pytest.mark.parametrize("nodes", [None, [11], "ab", ["a", "b"], [11, 12, 13]])
    def test_malformed_node_list_is_left_out(self, nodes):
        geometry = [{"lat": 31.0, "lon": -97.0}, {"lat": 31.001, "lon": -97.0}]
        way = {"type": "way", "id": 7, "nodes": nodes, "tags": {}, "geometry": geometry}

        with self._clients(lambda _req: httpx2.Response(200, json={"elements": [way]})):
            fc = tiny_osm.fetch(
                -97.01,
                30.99,
                -96.99,
                31.01,
                '["highway"]',
                servers=[_MIRROR],
                include_node_ids=True,
            )
        assert "osm_nodes" not in fc["features"][0]["properties"]

    def test_server_failure_raises_overpass_error(self):
        with (
            self._clients(lambda _req: httpx2.Response(400)),
            pytest.raises(
                tiny_osm.OverpassError, match="Last failure: Client error '400 Bad Request'"
            ),
        ):
            tiny_osm.fetch(*self._BBOX, '["highway"]', servers=[_MIRROR])


class TestInvalidCoordinates:
    def _fetch(self, elements: list[dict[str, object]]) -> dict[str, object]:
        client = httpx2.Client(
            transport=httpx2.MockTransport(
                lambda _req: httpx2.Response(200, json={"elements": elements})
            )
        )
        with patch.dict("tiny_osm._transport._CLIENTS", {_MIRROR: client}):
            return tiny_osm.fetch(
                -97.01, 30.99, -96.99, 31.01, '["a"]', servers=[_MIRROR], include_nodes=True
            )

    @pytest.mark.parametrize("lat", [float("nan"), float("inf"), 95.0, 1e308])
    def test_way_or_node_outside_wgs84_is_dropped(self, lat):
        good = {"lat": 31.0, "lon": -97.0}
        way = {"type": "way", "id": 1, "tags": {}, "geometry": [good, {"lat": lat, "lon": -97.0}]}
        node = {"type": "node", "id": 2, "lat": lat, "lon": -97.0, "tags": {"a": "b"}}
        # NaN and infinity reach the converter only from a cache file, never over the wire.
        assert elements_to_features([{"elements": [way, node]}])["features"] == []

    def test_relation_copy_with_bad_member_yields_to_a_complete_copy(self):
        pts = [(-97.0, 30.9), (-96.9, 30.9), (-96.9, 31.0), (-97.0, 31.0), (-97.0, 30.9)]
        ring = [{"lon": x, "lat": y} for x, y in pts]
        bad = [{"lon": -97.0, "lat": -1e308}, *ring[1:-1], {"lon": -97.0, "lat": -1e308}]

        def relation(geometry: list[dict[str, float]]) -> dict[str, object]:
            outer = {"type": "way", "ref": 1, "role": "outer", "geometry": geometry}
            return {
                "type": "relation",
                "id": 3,
                "tags": {"type": "multipolygon"},
                "members": [outer],
            }

        (feature,) = self._fetch([relation(bad), relation(ring)])["features"]
        assert feature["geometry"]["type"] == "Polygon"

    @pytest.mark.parametrize("bad", [{"lon": 2, "lat": None}, {"lon": 2}, {"lon": True, "lat": 1}])
    def test_malformed_copy_after_a_good_one_is_ignored(self, bad):
        good = [{"lon": 1, "lat": 1}, {"lon": 2, "lat": 2}]
        copies = [
            {"type": "way", "id": 7, "tags": {}, "geometry": g} for g in (good, [good[0], bad])
        ]
        node = {"type": "node", "id": 8, "tags": {"a": "b"}, **bad}
        fc = elements_to_features([{"elements": [*copies, node]}])
        assert [f["id"] for f in fc["features"]] == ["way/7"]

    def test_osm_nodes_tag_never_shows(self):
        node = {"type": "node", "id": 2, "lat": 31.0, "lon": -97.0, "tags": {"osm_nodes": "x"}}
        assert "osm_nodes" not in self._fetch([node])["features"][0]["properties"]


def test_server_secrets_stay_out_of_errors_and_logs():
    secret = "https://user:hunter2@osm.example/api/interpreter?key=hunter2"
    answers = iter([httpx2.Response(200, json={"error": "banned"}), httpx2.Response(400)])

    def handler(req: httpx2.Request) -> httpx2.Response:
        if req.url.path.endswith("/status"):
            return httpx2.Response(200, text="Rate limit: 0")
        return next(answers)

    clients = {secret: httpx2.Client(transport=httpx2.MockTransport(handler))}
    with (
        patch.dict("tiny_osm._transport._CLIENTS", clients),
        patch("tiny_osm._transport.time.sleep"),
        patch("tiny_osm._transport.logger") as log,
        pytest.raises(tiny_osm.OverpassError) as raised,
    ):
        tiny_osm.fetch(-97.01, 30.99, -96.99, 31.01, '["a"]', servers=[secret])
    logged = " ".join(str(c) for c in log.mock_calls)
    assert "osm.example" in str(raised.value)
    assert "hunter2" not in str(raised.value)
    assert "osm.example" in logged
    assert "hunter2" not in logged


@pytest.mark.parametrize("status", [400, 504])
def test_failed_fetch_leaves_no_frame_behind(status):
    # A frame kept alive by a traceback cycle would hold the features merged so far.
    from tiny_osm._transport import fetch_one_query

    nodes = [
        {"type": "node", "id": i, "lat": 31.0, "lon": -97.0, "tags": {"a": "b"}} for i in range(50)
    ]

    def handler(req: httpx2.Request) -> httpx2.Response:
        if "second" in parse_qs(req.content.decode())["data"][0]:
            return httpx2.Response(status)
        return httpx2.Response(200, json={"elements": nodes})

    clients = {_MIRROR: httpx2.Client(transport=httpx2.MockTransport(handler))}
    codes = {fetch_one_query.__code__, tiny_osm.fetch.__code__}

    def live_frames() -> set[int]:
        return {
            id(o) for o in gc.get_objects() if isinstance(o, types.FrameType) and o.f_code in codes
        }

    gc.collect()
    gc.disable()
    try:
        # Earlier tests may keep their own frames alive through stored exceptions.
        before = live_frames()
        with (
            patch.dict("tiny_osm._transport._CLIENTS", clients),
            patch("tiny_osm._transport.time.sleep"),
            pytest.raises(tiny_osm.OverpassError),
        ):
            tiny_osm.fetch(
                -97.01, 30.99, -96.99, 31.01, ['["first"]', '["second"]'], servers=[_MIRROR]
            )
        left = live_frames() - before
    finally:
        gc.enable()
    assert left == set()


@pytest.mark.parametrize("name", ["fetch", "configure_logger"])
def test_public_annotations_resolve_at_runtime(name):
    # Docs tools and argument parsers read the hints with typing.get_type_hints.
    assert typing.get_type_hints(getattr(tiny_osm, name))
