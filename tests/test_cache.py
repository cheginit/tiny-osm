"""Tests for the on-disk answer cache."""

from __future__ import annotations

from unittest.mock import patch

import httpx2
import pytest

import tiny_osm
from tiny_osm import _cache
from tiny_osm._transport import resolve_servers

_MIRROR = "https://overpass-api.de/api/interpreter"
_BBOX = (-97.01, 30.99, -96.99, 31.01)
_WAY = {
    "type": "way",
    "id": 7,
    "tags": {"highway": "primary", "name": "Ñandú"},
    "geometry": [{"lat": 31.0, "lon": -97.0}, {"lat": 31.001, "lon": -97.001}],
}


@pytest.fixture
def posts():
    sent: list[bytes] = []

    def handler(req: httpx2.Request) -> httpx2.Response:
        sent.append(req.content)
        return httpx2.Response(200, json={"elements": [_WAY]})

    client = httpx2.Client(transport=httpx2.MockTransport(handler))
    with patch.dict("tiny_osm._transport._CLIENTS", {_MIRROR: client}):
        yield sent


def _fetch(**kwargs):
    return tiny_osm.fetch(*_BBOX, '["highway"]', servers=[_MIRROR], **kwargs)


def test_repeat_query_is_served_from_cache(posts, tmp_path):
    first = _fetch(cache_dir=tmp_path / "new")
    second = _fetch(cache_dir=tmp_path / "new")
    assert len(posts) == 1
    assert first == second
    assert second["features"][0]["properties"]["name"] == "Ñandú"
    assert [p.suffix for p in (tmp_path / "new").iterdir()] == [".json"]


def test_cache_key_includes_date(posts, tmp_path):
    _fetch(cache_dir=tmp_path)
    _fetch(cache_dir=tmp_path, date="2020-01-01")
    assert len(posts) == 2


def test_cache_key_includes_the_servers_but_not_their_order(tmp_path):
    other = "https://overpass.private.coffee/api/interpreter"
    sent: list[str] = []

    def handler(req: httpx2.Request) -> httpx2.Response:
        sent.append(str(req.url))
        return httpx2.Response(200, json={"elements": [_WAY]})

    client = httpx2.Client(transport=httpx2.MockTransport(handler))
    with patch.dict("tiny_osm._transport._CLIENTS", {_MIRROR: client, other: client}):
        for servers in ([_MIRROR], [other], [_MIRROR, other], [other, _MIRROR]):
            tiny_osm.fetch(*_BBOX, '["highway"]', servers=servers, cache_dir=tmp_path)
    assert len(sent) == 3
    assert len(list(tmp_path.iterdir())) == 3


@pytest.mark.parametrize(
    ("spelling", "same_as"),
    [
        ("https://user:@osm.example/api/interpreter", "https://user@osm.example/api/interpreter"),
        ("https://osm.example/%61pi/interpreter", "https://osm.example/api/interpreter"),
        ("https://osm.example/a%2fb/interpreter", "https://osm.example/a%2Fb/interpreter"),
        ("https://osm.example/api/interpreter?r=%65u", "https://osm.example/api/interpreter?r=eu"),
        ("https://u:p%2f@osm.example/api", "https://u:p%2F@osm.example/api"),
    ],
)
def test_spellings_of_one_server_share_a_cache_entry(spelling, same_as):
    assert _cache.key([spelling], "q") == _cache.key([same_as], "q")


@pytest.mark.parametrize(
    ("server", "other"),
    [
        ("https://osm.example/a%2Fb/interpreter", "https://osm.example/a/b/interpreter"),
        ("https://osm.example/eu/%2e%2E/api", "https://osm.example/api"),
        ("https://eu@osm.example/api", "https://world@osm.example/api"),
        ("https://user:secret@osm.example/api", "https://user@osm.example/api"),
        ("https://u:pw:@osm.example/api", "https://u:pw@osm.example/api"),
        ("https://osm.example/api?r=%2%45", "https://osm.example/api?r=%2E"),
    ],
)
def test_distinct_servers_keep_distinct_cache_entries(server, other):
    assert _cache.key([server], "q") != _cache.key([other], "q")


def test_cache_key_of_a_plain_server_list_is_unchanged():
    # Entries written by earlier releases must still be found.
    servers = [
        "https://overpass.private.coffee/api/interpreter",
        _MIRROR,
        "https://osm.example?region=eu",
        "https://osm.example",
        "https://user:pw@osm.example/api/interpreter",
    ]
    resolved = resolve_servers(servers)
    assert _cache.key(resolved, "q") == "\n".join([*sorted(resolved), "", "q"])


def test_env_variable_sets_cache_dir(posts, tmp_path, monkeypatch):
    monkeypatch.setenv("TINY_OSM_CACHE_DIR", str(tmp_path))
    _fetch()
    _fetch()
    assert len(posts) == 1


@pytest.mark.parametrize("cache_dir", ["", "  "])
def test_empty_cache_dir_is_rejected(posts, cache_dir):
    with pytest.raises(tiny_osm.ValidationError, match="cache_dir"):
        tiny_osm.fetch(*_BBOX, '["highway"]', servers=[_MIRROR], cache_dir=cache_dir)
    assert posts == []


def test_no_cache_by_default(posts, monkeypatch):
    monkeypatch.delenv("TINY_OSM_CACHE_DIR", raising=False)
    _fetch()
    _fetch()
    assert len(posts) == 2


@pytest.mark.parametrize(
    "content",
    [
        b"{not json",
        b"[]",
        b'{"remark": "x"}',
        b'{"elements": [], "remark": "runtime error: Query timed out"}',
        b'{"elements": [], "error": "banned"}',
    ],
)
def test_unusable_cache_file_is_refetched_and_replaced(posts, tmp_path, content):
    _fetch(cache_dir=tmp_path)
    (cached,) = tmp_path.iterdir()
    cached.write_bytes(content)
    _fetch(cache_dir=tmp_path)
    _fetch(cache_dir=tmp_path)
    assert len(posts) == 2
    assert cached.read_bytes() != content


def test_failed_write_leaves_no_partial_file(tmp_path, monkeypatch):
    def boom(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr("tiny_osm._cache.json.dumps", boom)
    with pytest.raises(OSError, match="disk full"):
        _cache.save(tmp_path, "q", {"elements": []})
    assert list(tmp_path.iterdir()) == []
