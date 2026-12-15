"""fetch() end to end against recorded Overpass answers, served over HTTP on localhost.

The answers in tests/data/overpass are real; `pixi r record-fixtures` re-records them
after a change to the query text.
"""

from __future__ import annotations

import importlib.util
import threading
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from shapely.geometry import shape

import tiny_osm

if TYPE_CHECKING:
    from collections.abc import Iterator

_spec = importlib.util.spec_from_file_location(
    "overpass_replay", Path(__file__).with_name("overpass_replay.py")
)
assert _spec is not None
assert _spec.loader is not None
replay = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(replay)


@pytest.fixture(scope="module")
def server_url() -> Iterator[str]:
    server = replay.make_server(replay.FIXTURES)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield replay.url(server)
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(
    ("name", "bbox", "count"),
    [
        (name, bbox, count)
        for (name, bbox), count in zip(replay.FIXTURE_CASES, (306, 3), strict=True)
    ],
)
def test_fetch_converts_recorded_answers(server_url, name, bbox, count):
    fc = tiny_osm.fetch(*bbox, getattr(tiny_osm.OSMFilters, name), servers=[server_url])
    ids = [f["id"] for f in fc["features"]]
    assert len(ids) == len(set(ids)) == count
    assert all(shape(f["geometry"]).is_valid for f in fc["features"])
    if name == "WATER_BODY":
        lake = next(f for f in fc["features"] if f["id"] == "relation/32671")
        assert lake["geometry"]["type"] in ("Polygon", "MultiPolygon")


def test_query_without_a_recorded_answer_fails_at_once(server_url):
    with pytest.raises(tiny_osm.OverpassError, match="400"):
        tiny_osm.fetch(-97.745, 30.265, -97.741, 30.269, '["amenity"]', servers=[server_url])
