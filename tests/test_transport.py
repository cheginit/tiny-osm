"""Tests for tiny_osm._transport."""

from __future__ import annotations

import gc
import json
import time
import types
from unittest.mock import MagicMock, patch

import httpx2
import msgspec
import pytest

from tiny_osm import _transport
from tiny_osm._transport import (
    _COOLDOWN_UNTIL,
    _client,
    _is_retryable,
    _overpass_pause,
    _read_answer,
    fetch_one_query,
    resolve_servers,
)
from tiny_osm.exceptions import ValidationError

_MIRROR = "https://overpass-api.de/api/interpreter"


def test_fragment_is_dropped_and_query_kept():
    servers = [f"{_MIRROR}#a", f"{_MIRROR}#b", f"{_MIRROR}?x=1#c"]
    assert resolve_servers(servers) == [_MIRROR, f"{_MIRROR}?x=1"]


@pytest.mark.parametrize("servers", [[None], [_MIRROR, None], [b"https://osm.example"], 123])
def test_non_string_server_is_rejected(servers):
    with pytest.raises(ValidationError, match="sequence of URLs"):
        resolve_servers(servers)


def test_servers_may_be_an_iterator():
    assert resolve_servers(iter([_MIRROR])) == [_MIRROR]


def test_empty_path_is_the_root_path():
    assert resolve_servers(["https://osm.example", "https://osm.example/"]) == [
        "https://osm.example/"
    ]


@pytest.mark.parametrize(
    "path", ["/api%2Finterpreter", "/user%23one/interpreter", "/a%3Fb/interpreter"]
)
def test_encoded_path_is_kept(path):
    assert resolve_servers([f"https://osm.example{path}"]) == [f"https://osm.example{path}"]


def test_failover_success_leaves_no_frame_behind():
    # A frame kept alive by a traceback cycle would hold every answer it read.
    backup = "https://backup.example/api/interpreter"
    clients = {
        _MIRROR: httpx2.Client(transport=httpx2.MockTransport(lambda _r: httpx2.Response(504))),
        backup: httpx2.Client(
            transport=httpx2.MockTransport(lambda _r: httpx2.Response(200, json={"elements": []}))
        ),
    }

    def live_frames() -> set[int]:
        code = fetch_one_query.__code__
        return {
            id(o) for o in gc.get_objects() if isinstance(o, types.FrameType) and o.f_code is code
        }

    gc.collect()
    gc.disable()
    try:
        # Earlier tests may keep their own frames alive through stored exceptions.
        before = live_frames()
        with patch.dict("tiny_osm._transport._CLIENTS", clients):
            assert fetch_one_query("q", [_MIRROR, backup]) == {"elements": []}
        left = live_frames() - before
    finally:
        gc.enable()
    assert left == set()


@pytest.mark.parametrize("port", [0, 65536])
def test_out_of_range_port_raises(port):
    with pytest.raises(ValidationError, match="http or https"):
        resolve_servers([f"https://overpass.example.org:{port}/api/interpreter"])


def _undecodable_429(_req: httpx2.Request) -> httpx2.Response:
    return httpx2.Response(
        429, headers={"Content-Encoding": "gzip"}, stream=httpx2.ByteStream(b"not gzip")
    )


@pytest.mark.parametrize(
    "server", ["http://[fe80::1%25\u00e9]/api/interpreter", "https://h/" + "\u00e9" * 10922]
)
def test_server_without_a_usable_key_is_rejected(server):
    with pytest.raises(ValidationError):
        resolve_servers([_MIRROR, server])


def test_ip_address_spellings_share_one_cooldown():
    spellings = [
        "https://[2001:db8::1]/api/interpreter",
        "https://[2001:DB8::1]/api/interpreter",
        "https://[2001:db8:0:0:0:0:0:1]/api/interpreter",
    ]
    assert len({_transport._server(s) for s in resolve_servers(spellings)}) == 1


class _FailingClose(httpx2.SyncByteStream):
    def close(self) -> None:
        raise OSError("connection reset while closing")

    def __iter__(self):
        yield b"oops"


def test_a_429_survives_an_error_closing_the_stream(monkeypatch):
    monkeypatch.setattr(_transport, "_COOLDOWN_UNTIL", {})
    backup = "https://backup.example/api/interpreter"
    clients = {
        _MIRROR: httpx2.Client(
            transport=httpx2.MockTransport(lambda _r: httpx2.Response(429, stream=_FailingClose()))
        ),
        backup: httpx2.Client(
            transport=httpx2.MockTransport(lambda _r: httpx2.Response(200, json={"elements": []}))
        ),
    }
    with patch.dict("tiny_osm._transport._CLIENTS", clients):
        assert fetch_one_query("q", [_MIRROR, backup]) == {"elements": []}
    assert _transport._cooldown_left(_MIRROR) > 0


def test_undecodable_429_from_interpreter_starts_the_cooldown(monkeypatch):
    monkeypatch.setattr(_transport, "_COOLDOWN_UNTIL", {})
    backup = "https://backup.example/api/interpreter"
    clients = {
        _MIRROR: httpx2.Client(transport=httpx2.MockTransport(_undecodable_429)),
        backup: httpx2.Client(
            transport=httpx2.MockTransport(lambda _r: httpx2.Response(200, json={"elements": []}))
        ),
    }
    with patch.dict("tiny_osm._transport._CLIENTS", clients):
        assert fetch_one_query("q", [_MIRROR, backup]) == {"elements": []}
    assert _transport._cooldown_left(_MIRROR) > 0


def test_undecodable_429_from_status_starts_the_cooldown(monkeypatch):
    monkeypatch.setattr(_transport, "_COOLDOWN_UNTIL", {})
    clients = {_MIRROR: httpx2.Client(transport=httpx2.MockTransport(_undecodable_429))}
    with patch.dict("tiny_osm._transport._CLIENTS", clients):
        _transport._overpass_pause(_MIRROR, set())
    assert _transport._cooldown_left(_MIRROR) > 0


@pytest.mark.parametrize(
    ("server", "status"),
    [
        ("https://h.example/api/interpreter?key=abc", "https://h.example/api/status?key=abc"),
        (
            "https://h.example/api/interpreter?key=/interpreter",
            "https://h.example/api/status?key=/interpreter",
        ),
        ("https://h.example/api/other?key=/interpreter", None),
        # A host named "interpreter" has no /interpreter path, so no status page.
        ("https://interpreter?x=1", None),
        ("https://interpreter", None),
    ],
)
def test_status_url_keeps_the_query(server, status):
    asked: list[str] = []

    def handler(req: httpx2.Request) -> httpx2.Response:
        asked.append(str(req.url))
        return httpx2.Response(200, text="Rate limit: 0")

    with patch.dict(
        "tiny_osm._transport._CLIENTS",
        {server: httpx2.Client(transport=httpx2.MockTransport(handler))},
    ):
        _transport._overpass_pause(server, set())
    assert asked == ([] if status is None else [status])


def test_a_429_holds_back_every_url_of_that_server(monkeypatch):
    monkeypatch.setattr(_transport, "_COOLDOWN_UNTIL", {})
    first = "https://user@osm.example/api/interpreter"
    second = "https://osm.example/other/interpreter?key=1"
    events: list[str] = []

    def handler(req: httpx2.Request) -> httpx2.Response:
        events.append(req.url.path)
        return httpx2.Response(429)

    clients = {u: httpx2.Client(transport=httpx2.MockTransport(handler)) for u in (first, second)}
    with (
        patch.dict("tiny_osm._transport._CLIENTS", clients),
        patch(
            "tiny_osm._transport.time.sleep", side_effect=lambda s: events.append(f"sleep {s:.0f}")
        ),
        patch("tiny_osm._transport._overpass_pause", return_value=None),
        pytest.raises(httpx2.HTTPStatusError),
    ):
        fetch_one_query("q", [first, second])
    # The second URL waits out the first one's 30 s cooldown before its first query.
    assert events[:3] == ["/api/interpreter", "sleep 30", "/other/interpreter"]


def _mock_status(text: str) -> MagicMock:
    """Return a mock httpx2.Response whose .text == text."""
    m = MagicMock(spec=httpx2.Response)
    m.text = text
    m.raise_for_status = MagicMock()
    return m


class TestOverpassPause:
    def _patch_client_get(self, return_value=None, side_effect=None):
        """Patch the module-level client's streamed GET for a single mirror."""

        def opened(resp):
            cm = MagicMock()
            cm.__enter__.return_value = resp
            cm.__exit__.return_value = False
            return cm

        mock_client = MagicMock(spec=httpx2.Client)
        if isinstance(side_effect, list):
            mock_client.stream.side_effect = [opened(r) for r in side_effect]
        elif side_effect is not None:
            mock_client.stream.side_effect = side_effect
        else:
            mock_client.stream.return_value = opened(return_value)
        return patch.dict("tiny_osm._transport._CLIENTS", {_MIRROR: mock_client})

    def test_returns_immediately_when_slots_available(self):
        status = "Connected as: 1\nCurrent time: T\nAnnounced endpoint: x\nRate limit: 2\n2 slots available now.\nCurrently running queries:"
        with (
            self._patch_client_get(return_value=_mock_status(status)),
            patch("tiny_osm._transport.time.sleep") as mock_sleep,
        ):
            _overpass_pause(_MIRROR, set())  # must return without sleeping
        mock_sleep.assert_not_called()

    def test_returns_immediately_for_zero_rate_limit(self):
        status = "Connected as: 1\nCurrent time: T\nAnnounced endpoint: none\nRate limit: 0\nCurrently running queries:"
        with (
            self._patch_client_get(return_value=_mock_status(status)),
            patch("tiny_osm._transport.time.sleep") as mock_sleep,
        ):
            _overpass_pause(_MIRROR, set())  # private.coffee pattern - no slot management
        mock_sleep.assert_not_called()

    def test_waits_when_slot_line_says_slot_available_after(self):
        status = "Connected as: 1\nCurrent time: T\nAnnounced endpoint: x\nRate limit: 2\nSlot available after: 2026-01-01T00:00:00Z, in 7 seconds.\nCurrently running queries:"
        with (
            self._patch_client_get(return_value=_mock_status(status)),
            patch("tiny_osm._transport.time.sleep") as mock_sleep,
        ):
            _overpass_pause(_MIRROR, set())
            mock_sleep.assert_called_once_with(7.0)

    def test_announced_slot_wait_is_capped(self):
        status = "Rate limit: 2\nSlot available after: 2026-01-01T00:00:00Z, in 86400 seconds."
        with (
            self._patch_client_get(return_value=_mock_status(status)),
            patch("tiny_osm._transport.time.sleep") as mock_sleep,
        ):
            _overpass_pause(_MIRROR, set())
        mock_sleep.assert_called_once_with(60)

    def test_returns_immediately_on_status_error(self):
        with (
            self._patch_client_get(side_effect=httpx2.ConnectError("unreachable")),
            patch("tiny_osm._transport.time.sleep") as mock_sleep,
        ):
            _overpass_pause(_MIRROR, set())  # must not raise
        mock_sleep.assert_not_called()

    def test_slot_line_follows_rate_limit_without_announced_endpoint(self):
        status = "Connected as: 1\nCurrent time: T\nRate limit: 2\n0 slots available now."
        with (
            self._patch_client_get(return_value=_mock_status(status)),
            patch("tiny_osm._transport.time.sleep") as mock_sleep,
        ):
            _overpass_pause(_MIRROR, set())
        assert mock_sleep.call_count == _transport._STATUS_POLL_MAX

    def test_server_without_interpreter_path_skips_status(self):
        mock_client = MagicMock(spec=httpx2.Client)
        url = "https://overpass.example.org/query"
        with patch.dict("tiny_osm._transport._CLIENTS", {url: mock_client}):
            _overpass_pause(url, set())
        mock_client.get.assert_not_called()

    def test_polls_until_slot_available(self):
        no_slot = "Connected as: 1\nCurrent time: T\nAnnounced endpoint: x\nRate limit: 2\n0 slots available now.\nCurrently running queries:"
        has_slot = "Connected as: 1\nCurrent time: T\nAnnounced endpoint: x\nRate limit: 2\n1 slots available now.\nCurrently running queries:"
        responses = [_mock_status(no_slot), _mock_status(no_slot), _mock_status(has_slot)]
        with (
            self._patch_client_get(side_effect=responses),
            patch("tiny_osm._transport.time.sleep") as mock_sleep,
        ):
            _overpass_pause(_MIRROR, set())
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

    @pytest.mark.parametrize("status", [301, 302, 307, 403, 406])
    def test_redirect_and_ban_are_retryable(self, status):
        # A redirect or a ban is about one mirror; the next one may answer.
        assert _is_retryable(_http_error(status))

    def test_404_not_retryable(self):
        assert not _is_retryable(_http_error(404))

    def test_400_not_retryable(self):
        assert not _is_retryable(_http_error(400))

    def test_transport_error_is_retryable(self):
        assert _is_retryable(httpx2.ConnectError("connection refused"))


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
    return patch.dict("tiny_osm._transport._CLIENTS", clients)


class TestFetchOneQuery:
    def test_html_200_falls_over_to_next_mirror(self):
        responses = {
            _MIRROR: httpx2.Response(200, text=_DB_DOWN_PAGE),
            _MIRROR_B: httpx2.Response(200, json={"elements": []}),
        }
        with _mock_clients(responses), patch("tiny_osm._transport.logger") as mock_logger:
            assert fetch_one_query("q", [_MIRROR, _MIRROR_B]) == {"elements": []}
        logged = mock_logger.warning.call_args.args[0]
        assert "Error: runtime error: open64" in logged
        assert "<strong" not in logged

    @pytest.mark.parametrize(
        ("body", "logged"),
        [
            (
                {
                    "elements": [],
                    "remark": 'runtime error: Query timed out in "query" at line 1 after 2 seconds.',
                },
                "runtime error: Query timed out",
            ),
            (
                {"error": "Your queries are permanently banned from overpass-api.de."},
                "permanently banned",
            ),
            ({"error": "  "}, "an error with no message"),
        ],
    )
    def test_json_error_falls_over_to_next_mirror(self, body, logged):
        good = {"elements": [{"type": "way", "id": 1}]}
        responses = {
            _MIRROR: httpx2.Response(200, json=body),
            _MIRROR_B: httpx2.Response(200, json=good),
        }
        with _mock_clients(responses), patch("tiny_osm._transport.logger") as mock_logger:
            assert fetch_one_query("q", [_MIRROR, _MIRROR_B]) == good
        assert logged in mock_logger.warning.call_args.args[0]

    @pytest.mark.parametrize(
        "body", [b"null", b"[]", b"123", b'{"message": "Service unavailable"}']
    )
    def test_json_without_an_elements_list_falls_over(self, body):
        good = {"elements": [{"type": "way", "id": 1}]}
        responses = {
            _MIRROR: httpx2.Response(200, content=body),
            _MIRROR_B: httpx2.Response(200, json=good),
        }
        with _mock_clients(responses):
            assert fetch_one_query("q", [_MIRROR, _MIRROR_B]) == good

    @pytest.mark.parametrize(
        "error", [httpx2.DecodingError("bad gzip"), httpx2.TooManyRedirects("loop")]
    )
    def test_request_error_falls_over(self, error):
        def fail(_req: httpx2.Request) -> httpx2.Response:
            raise error

        good = {"elements": [{"type": "way", "id": 1}]}
        clients = {
            _MIRROR: httpx2.Client(transport=httpx2.MockTransport(fail)),
            _MIRROR_B: httpx2.Client(
                transport=httpx2.MockTransport(lambda _req: httpx2.Response(200, json=good))
            ),
        }
        with (
            patch.dict("tiny_osm._transport._CLIENTS", clients),
            patch("tiny_osm._transport.time.sleep"),
        ):
            assert fetch_one_query("q", [_MIRROR, _MIRROR_B]) == good

    @pytest.mark.parametrize("status", [301, 403, 406])
    def test_redirect_or_ban_falls_over(self, status):
        good = {"elements": [{"type": "way", "id": 1}]}
        responses = {
            _MIRROR: httpx2.Response(status),
            _MIRROR_B: httpx2.Response(200, json=good),
        }
        with _mock_clients(responses):
            assert fetch_one_query("q", [_MIRROR, _MIRROR_B]) == good

    @pytest.mark.parametrize("status", [403, 406])
    def test_refusing_mirror_is_not_asked_again(self, status):
        posts: list[str] = []

        def answer(code: int):
            def handler(req: httpx2.Request) -> httpx2.Response:
                if req.method == "POST":
                    posts.append(str(req.url))
                return httpx2.Response(code)

            return httpx2.Client(transport=httpx2.MockTransport(handler))

        clients = {_MIRROR: answer(status), _MIRROR_B: answer(504)}
        with (
            patch.dict("tiny_osm._transport._CLIENTS", clients),
            patch("tiny_osm._transport.time.sleep"),
            pytest.raises(httpx2.HTTPStatusError),
        ):
            fetch_one_query("q", [_MIRROR, _MIRROR_B])
        assert posts == [_MIRROR, _MIRROR_B, _MIRROR_B, _MIRROR_B]

    @pytest.mark.parametrize("status", [403, 406])
    def test_status_refusal_stops_queries_to_that_mirror(self, status):
        posts: list[str] = []

        def handler(req: httpx2.Request) -> httpx2.Response:
            if req.method == "GET":
                return httpx2.Response(status)
            posts.append(str(req.url))
            return httpx2.Response(504)

        client = httpx2.Client(transport=httpx2.MockTransport(handler))
        with (
            patch.dict("tiny_osm._transport._CLIENTS", {_MIRROR: client}),
            patch("tiny_osm._transport.time.sleep") as mock_sleep,
            pytest.raises(httpx2.HTTPStatusError),
        ):
            fetch_one_query("q", [_MIRROR])
        assert posts == [_MIRROR]
        assert mock_sleep.call_count == 1  # the wait after round 1 only

    def test_status_refusal_is_the_reported_failure(self):
        def handler(req: httpx2.Request) -> httpx2.Response:
            return httpx2.Response(403 if req.method == "GET" else 504)

        client = httpx2.Client(transport=httpx2.MockTransport(handler))
        with (
            patch.dict("tiny_osm._transport._CLIENTS", {_MIRROR: client}),
            patch("tiny_osm._transport.time.sleep"),
            pytest.raises(httpx2.HTTPStatusError) as err,
        ):
            fetch_one_query("q", [_MIRROR])
        assert err.value.response.status_code == 403
        assert str(err.value.request.url).endswith("/status")

    def test_every_mirror_refusing_ends_without_a_round_wait(self):
        responses = {_MIRROR: httpx2.Response(403), _MIRROR_B: httpx2.Response(406)}
        with (
            _mock_clients(responses),
            patch("tiny_osm._transport.time.sleep") as mock_sleep,
            pytest.raises(httpx2.HTTPStatusError),
        ):
            fetch_one_query("q", [_MIRROR, _MIRROR_B])
        mock_sleep.assert_not_called()

    def test_400_raises_without_trying_the_next_mirror(self):
        hits: list[str] = []

        def handler(req: httpx2.Request) -> httpx2.Response:
            hits.append(str(req.url))
            return httpx2.Response(400)

        clients = {
            u: httpx2.Client(transport=httpx2.MockTransport(handler)) for u in (_MIRROR, _MIRROR_B)
        }
        with (
            patch.dict("tiny_osm._transport._CLIENTS", clients),
            patch("tiny_osm._transport.time.sleep"),
            pytest.raises(httpx2.HTTPStatusError),
        ):
            fetch_one_query("q", [_MIRROR, _MIRROR_B])
        assert hits == [_MIRROR]

    def test_remark_without_runtime_error_is_an_answer(self):
        body = {"elements": [], "remark": "runtime remark: Timeout is 180 and maxsize is 512 MB."}
        with _mock_clients({_MIRROR: httpx2.Response(200, json=body)}):
            assert fetch_one_query("q", [_MIRROR]) == body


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
        return patch.dict("tiny_osm._transport._CLIENTS", clients)

    def test_next_query_skips_mirror_that_answered_429(self):
        hits: list[str] = []
        with (
            self._clients(hits),
            patch.dict("tiny_osm._transport._COOLDOWN_UNTIL", clear=True),
            patch("tiny_osm._transport.time.sleep") as mock_sleep,
        ):
            fetch_one_query("q1", [_MIRROR, _MIRROR_B])
            fetch_one_query("q2", [_MIRROR, _MIRROR_B])
        assert hits == [_MIRROR, _MIRROR_B, _MIRROR_B]
        mock_sleep.assert_not_called()

    def test_expired_cooldown_keeps_the_caller_order(self):
        hits: list[str] = []

        def handler(req: httpx2.Request) -> httpx2.Response:
            hits.append(str(req.url))
            return httpx2.Response(200, json={"elements": []})

        clients = {
            u: httpx2.Client(transport=httpx2.MockTransport(handler)) for u in (_MIRROR, _MIRROR_B)
        }
        expired = time.monotonic() - 100
        with (
            patch.dict("tiny_osm._transport._CLIENTS", clients),
            patch.dict(
                "tiny_osm._transport._COOLDOWN_UNTIL",
                {_transport._server(_MIRROR): expired},
                clear=True,
            ),
        ):
            fetch_one_query("q", [_MIRROR, _MIRROR_B])
        assert hits == [_MIRROR]

    def test_status_429_in_a_retry_round_tries_a_free_mirror_first(self):
        hits: list[tuple[str, str]] = []
        b_posts = iter([503, 200])

        def handler(req: httpx2.Request) -> httpx2.Response:
            url = str(req.url)
            hits.append((req.method, url))
            if url.endswith("/status"):
                status = 429 if url.startswith(_MIRROR.rsplit("/", 1)[0]) else 200
                return httpx2.Response(status, text="Rate limit: 0")
            if url == _MIRROR:
                return httpx2.Response(503)
            return httpx2.Response(next(b_posts), json={"elements": []})

        clients = {
            u: httpx2.Client(transport=httpx2.MockTransport(handler)) for u in (_MIRROR, _MIRROR_B)
        }
        with (
            patch.dict("tiny_osm._transport._CLIENTS", clients),
            patch.dict("tiny_osm._transport._COOLDOWN_UNTIL", clear=True),
            patch("tiny_osm._transport.time.sleep") as mock_sleep,
        ):
            assert fetch_one_query("q", [_MIRROR, _MIRROR_B]) == {"elements": []}
        round_two = hits[2:]
        assert ("POST", _MIRROR) not in round_two
        assert round_two[-1] == ("POST", _MIRROR_B)
        assert [c.args[0] for c in mock_sleep.call_args_list] == [55.0]

    def test_status_429_starts_cooldown(self):
        client = httpx2.Client(transport=httpx2.MockTransport(lambda _req: httpx2.Response(429)))
        with (
            patch.dict("tiny_osm._transport._CLIENTS", {_MIRROR: client}),
            patch.dict("tiny_osm._transport._COOLDOWN_UNTIL", clear=True),
        ):
            _overpass_pause(_MIRROR, set())
            assert _COOLDOWN_UNTIL[_transport._server(_MIRROR)] - time.monotonic() > 29

    def test_waits_out_cooldown_when_only_mirror(self):
        hits: list[str] = []
        until = time.monotonic() + 30
        with (
            self._clients(hits),
            patch.dict(
                "tiny_osm._transport._COOLDOWN_UNTIL",
                {_transport._server(_MIRROR_B): until},
                clear=True,
            ),
            patch("tiny_osm._transport.time.sleep") as mock_sleep,
        ):
            assert fetch_one_query("q", [_MIRROR_B]) == {"elements": []}
        (waited,), _ = mock_sleep.call_args
        # (t + 30) - t can round above 30 when the clock has not ticked (Windows).
        assert 29 < waited <= 30 + 1e-6


def test_client_identifies_tiny_osm():
    with patch.dict("tiny_osm._transport._CLIENTS", clear=True):
        headers = _client(_MIRROR).headers
        _client(_MIRROR).close()
    assert headers["User-Agent"].startswith("tiny-osm")
    assert "github.com/cheginit/tiny-osm" in headers["Referer"]


@pytest.mark.parametrize("loads", [json.loads, msgspec.json.decode], ids=["json", "msgspec"])
@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (
            b'{"elements": [{"type": "way", "id": 1}]}',
            ({"elements": [{"type": "way", "id": 1}]}, None),
        ),
        (
            b'{"elements": [], "remark": "runtime error: timeout"}',
            ({"elements": [], "remark": "runtime error: timeout"}, "runtime error: timeout"),
        ),
        (
            b"<html><p><strong>Error</strong>: rate_limited</p></html>",
            (None, "Error: rate_limited"),
        ),
        (b"", (None, "")),
        (b'{"elements": [', (None, '{"elements": [')),
    ],
)
def test_both_decoders_read_answers_alike(monkeypatch, loads, content, expected):
    # msgspec is optional, so each decoder's errors must reach the same failover path.
    monkeypatch.setattr(_transport, "_json_loads", loads)
    assert _read_answer(httpx2.Response(200, content=content)) == expected
