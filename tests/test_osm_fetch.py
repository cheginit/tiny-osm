"""Tests for tiny_osm.osm_fetch."""

from __future__ import annotations

import time
from unittest.mock import MagicMock, patch

import httpx2
import pytest

import tiny_osm
from tiny_osm.osm_fetch import (
    _COOLDOWN_UNTIL,
    _bbox_area_m2,
    _build_overpass_query,
    _fetch_one_query,
    _is_retryable,
    _overpass_pause,
    _resolve_servers,
    _subdivide_bbox,
    _validate_bbox,
)


class TestValidateBbox:
    def test_valid_bbox_passes(self):
        _validate_bbox(-97.75, 30.25, -97.70, 30.30)  # no exception

    def test_left_ge_right_raises(self):
        with pytest.raises(ValueError, match="left"):
            _validate_bbox(-97.70, 30.25, -97.75, 30.30)

    def test_bottom_ge_top_raises(self):
        with pytest.raises(ValueError, match="bottom"):
            _validate_bbox(-97.75, 30.30, -97.70, 30.25)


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
        tiles = _subdivide_bbox(-97.75, 30.25, -97.70, 30.30)
        assert len(tiles) == 1
        assert tiles[0] == (-97.75, 30.25, -97.70, 30.30)

    def test_large_bbox_splits(self):
        # 10deg x 10deg box -- well over 2500 km2
        tiles = _subdivide_bbox(-100.0, 25.0, -90.0, 35.0)
        assert len(tiles) > 1
        # All tiles together should cover the original extent
        all_lefts = [t[0] for t in tiles]
        all_tops = [t[3] for t in tiles]
        assert min(all_lefts) == pytest.approx(-100.0)
        assert max(all_tops) == pytest.approx(35.0)


class TestBuildOverpassQuery:
    def test_query_format(self):
        q = _build_overpass_query(-97.75, 30.25, -97.70, 30.30, '["highway"]')
        assert "[out:json]" in q
        assert "[maxsize:" not in q
        assert "30.25,-97.75,30.3,-97.7" in q
        assert '["highway"]' in q
        assert "way" in q
        assert "relation" in q
        assert q.endswith("out geom;")
        assert ">;" not in q


_MIRROR = "https://overpass-api.de/api/interpreter"


def _mock_status(text: str) -> MagicMock:
    """Return a mock httpx2.Response whose .text == text."""
    m = MagicMock(spec=httpx2.Response)
    m.text = text
    m.raise_for_status = MagicMock()
    return m


class TestOverpassPause:
    def _patch_client_get(self, return_value=None, side_effect=None):
        """Patch the module-level client's .get for a single mirror."""
        mock_client = MagicMock(spec=httpx2.Client)
        if side_effect is not None:
            mock_client.get.side_effect = side_effect
        else:
            mock_client.get.return_value = return_value
        return patch.dict("tiny_osm.osm_fetch._CLIENTS", {_MIRROR: mock_client})

    def test_returns_immediately_when_slots_available(self):
        status = "Connected as: 1\nCurrent time: T\nAnnounced endpoint: x\nRate limit: 2\n2 slots available now.\nCurrently running queries:"
        with self._patch_client_get(return_value=_mock_status(status)):
            _overpass_pause(_MIRROR)  # must return without sleeping

    def test_returns_immediately_for_zero_rate_limit(self):
        status = "Connected as: 1\nCurrent time: T\nAnnounced endpoint: none\nRate limit: 0\nCurrently running queries:"
        with self._patch_client_get(return_value=_mock_status(status)):
            _overpass_pause(_MIRROR)  # private.coffee pattern - no slot management

    def test_waits_when_slot_line_says_slot_available_after(self):
        status = "Connected as: 1\nCurrent time: T\nAnnounced endpoint: x\nRate limit: 2\nSlot available after: 2026-01-01T00:00:00Z, in 7 seconds.\nCurrently running queries:"
        with (
            self._patch_client_get(return_value=_mock_status(status)),
            patch("tiny_osm.osm_fetch.time.sleep") as mock_sleep,
        ):
            _overpass_pause(_MIRROR)
            mock_sleep.assert_called_once_with(7.0)

    def test_returns_immediately_on_status_error(self):
        with self._patch_client_get(side_effect=httpx2.ConnectError("unreachable")):
            _overpass_pause(_MIRROR)  # must not raise

    def test_polls_until_slot_available(self):
        no_slot = "Connected as: 1\nCurrent time: T\nAnnounced endpoint: x\nRate limit: 2\n0 slots available now.\nCurrently running queries:"
        has_slot = "Connected as: 1\nCurrent time: T\nAnnounced endpoint: x\nRate limit: 2\n1 slots available now.\nCurrently running queries:"
        responses = [_mock_status(no_slot), _mock_status(no_slot), _mock_status(has_slot)]
        with (
            self._patch_client_get(side_effect=responses),
            patch("tiny_osm.osm_fetch.time.sleep") as mock_sleep,
        ):
            _overpass_pause(_MIRROR)
            assert mock_sleep.call_count == 2  # slept twice before slot was free


def _http_error(status: int) -> httpx2.HTTPStatusError:
    req = httpx2.Request("POST", _MIRROR)
    resp = httpx2.Response(status, request=req)
    return httpx2.HTTPStatusError(str(status), request=req, response=resp)


class TestIsRetryable:
    def test_429_is_retryable(self):
        assert _is_retryable(_http_error(429))

    def test_500_is_retryable(self):
        assert _is_retryable(_http_error(500))

    def test_503_is_retryable(self):
        assert _is_retryable(_http_error(503))

    def test_504_is_retryable(self):
        assert _is_retryable(_http_error(504))

    def test_404_not_retryable(self):
        assert not _is_retryable(_http_error(404))

    def test_400_not_retryable(self):
        assert not _is_retryable(_http_error(400))

    def test_transport_error_is_retryable(self):
        assert _is_retryable(httpx2.ConnectError("connection refused"))


class TestQueryOsmByBbox:
    def test_invalid_bbox_left_ge_right_raises(self):
        with pytest.raises(ValueError, match="left"):
            tiny_osm.fetch(-97.70, 30.25, -97.75, 30.30, tiny_osm.OSMFilters.HIGHWAY)

    def test_invalid_bbox_bottom_ge_top_raises(self):
        with pytest.raises(ValueError, match="bottom"):
            tiny_osm.fetch(-97.75, 30.30, -97.70, 30.25, tiny_osm.OSMFilters.HIGHWAY)

    @pytest.mark.network
    def test_fetch_streets(self, osm_streets_result):
        assert isinstance(osm_streets_result, dict)
        assert osm_streets_result["type"] == "FeatureCollection"
        features = osm_streets_result["features"]
        assert len(features) > 0
        # Streets should produce LineString (and occasionally tagged Point) features
        geom_types = {f["geometry"]["type"] for f in features}
        assert "LineString" in geom_types
        # Every feature carries osm_type and osm_id in properties
        assert all("osm_type" in f["properties"] for f in features)

    @pytest.mark.network
    def test_fetch_rivers(self, osm_rivers_result):
        assert isinstance(osm_rivers_result, dict)
        assert osm_rivers_result["type"] == "FeatureCollection"
        assert len(osm_rivers_result["features"]) > 0


_MIRROR_B = "https://overpass.example.org/api/interpreter"
_DB_DOWN_PAGE = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0 Strict//EN" "http://www.w3.org/TR/xhtml1/DTD/xhtml1-strict.dtd">
<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="en" lang="en">
<head>
  <meta http-equiv="content-type" content="text/html; charset=utf-8" lang="en"/>
  <title>OSM3S Response</title>
</head>
<body>
<p>The data included in this document is from www.openstreetmap.org. The data is made available under ODbL.</p>
<p><strong style="color:#FF0000">Error</strong>: runtime error: open64: 2 No such file or directory /opt/osm/db//osm3s_osm_base Dispatcher_Client::1 </p>
</body>
</html>
"""


def _mock_clients(responses: dict[str, httpx2.Response]):
    """Patch ``_CLIENTS`` with real clients whose transports answer from *responses*."""
    clients = {
        url: httpx2.Client(transport=httpx2.MockTransport(lambda _req, r=resp: r))
        for url, resp in responses.items()
    }
    return patch.dict("tiny_osm.osm_fetch._CLIENTS", clients)


class TestFetchOneQuery:
    def test_html_200_falls_over_to_next_mirror(self):
        responses = {
            _MIRROR: httpx2.Response(200, text=_DB_DOWN_PAGE),
            _MIRROR_B: httpx2.Response(200, json={"elements": []}),
        }
        with _mock_clients(responses), patch("tiny_osm.osm_fetch.logger") as mock_logger:
            assert _fetch_one_query("q", [_MIRROR, _MIRROR_B]) == {"elements": []}
        logged = mock_logger.warning.call_args.args[0]
        assert "Error: runtime error: open64" in logged
        assert "<strong" not in logged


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
        with patch.dict("tiny_osm.osm_fetch._CLIENTS", clients):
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
        assert _resolve_servers([_MIRROR_B]) == [_MIRROR_B]

    def test_default_without_env(self, monkeypatch):
        monkeypatch.delenv("TINY_OSM_SERVERS", raising=False)
        assert _resolve_servers(None)[0] == _MIRROR

    def test_single_string_is_one_server(self):
        assert _resolve_servers(_MIRROR_B) == [_MIRROR_B]

    def test_empty_servers_raises(self):
        with pytest.raises(ValueError, match="at least one"):
            tiny_osm.fetch(*self._BBOX, '["highway"]', servers=[])


class TestRateLimitCooldown:
    def _clients(self, hits: list[str]):
        """Mirror A always answers 429, mirror B answers JSON; record every POST."""

        def handler(req: httpx2.Request) -> httpx2.Response:
            hits.append(str(req.url))
            if str(req.url) == _MIRROR:
                return httpx2.Response(429)
            return httpx2.Response(200, json={"elements": []})

        clients = {
            u: httpx2.Client(transport=httpx2.MockTransport(handler)) for u in (_MIRROR, _MIRROR_B)
        }
        return patch.dict("tiny_osm.osm_fetch._CLIENTS", clients)

    def test_next_query_skips_mirror_that_answered_429(self):
        hits: list[str] = []
        with (
            self._clients(hits),
            patch.dict("tiny_osm.osm_fetch._COOLDOWN_UNTIL", clear=True),
            patch("tiny_osm.osm_fetch.time.sleep") as mock_sleep,
        ):
            _fetch_one_query("q1", [_MIRROR, _MIRROR_B])
            _fetch_one_query("q2", [_MIRROR, _MIRROR_B])
        assert hits == [_MIRROR, _MIRROR_B, _MIRROR_B]
        mock_sleep.assert_not_called()

    def test_status_429_starts_cooldown(self):
        client = httpx2.Client(transport=httpx2.MockTransport(lambda _req: httpx2.Response(429)))
        with (
            patch.dict("tiny_osm.osm_fetch._CLIENTS", {_MIRROR: client}),
            patch.dict("tiny_osm.osm_fetch._COOLDOWN_UNTIL", clear=True),
        ):
            _overpass_pause(_MIRROR)
            assert _COOLDOWN_UNTIL[_MIRROR] - time.monotonic() > 29

    def test_waits_out_cooldown_when_only_mirror(self):
        hits: list[str] = []
        until = time.monotonic() + 30
        with (
            self._clients(hits),
            patch.dict("tiny_osm.osm_fetch._COOLDOWN_UNTIL", {_MIRROR_B: until}, clear=True),
            patch("tiny_osm.osm_fetch.time.sleep") as mock_sleep,
        ):
            assert _fetch_one_query("q", [_MIRROR_B]) == {"elements": []}
        (waited,), _ = mock_sleep.call_args
        assert 29 < waited <= 30
