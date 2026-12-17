"""Offline tests of ``fetch(..., source="overturemaps")``.

A mock STAC host serves the catalog and each release's file index, and a local folder
stands in for Overture's S3 bucket with small GeoParquet files.
"""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx2
import pyarrow as pa
import pyarrow.fs as pafs
import pyarrow.parquet as pq
import pytest
import shapely

import tiny_osm
from tiny_osm import _overture, _transport
from tiny_osm._overture import matches

OSMFilters = tiny_osm.OSMFilters
BOX = (-88.17, 41.76, -88.14, 41.79)
STAC = "https://stac.overturemaps.org"
BUCKET = "overturemaps-us-west-2/release"
LATEST, OLDER = "2026-12-16.0", "2026-11-18.0"

_BBOX = pa.struct([(k, pa.float64()) for k in ("xmin", "ymin", "xmax", "ymax")])
_SOURCES = pa.list_(
    pa.struct([("property", pa.string()), ("dataset", pa.string()), ("record_id", pa.string())])
)
_SEGMENT = pa.schema(
    [
        ("id", pa.string()),
        ("sources", _SOURCES),
        ("subtype", pa.string()),
        ("class", pa.string()),
        ("geometry", pa.binary()),
        ("bbox", _BBOX),
    ]
)
_WATER = pa.schema(
    [
        ("id", pa.string()),
        ("sources", _SOURCES),
        ("source_tags", pa.map_(pa.string(), pa.string())),
        ("geometry", pa.binary()),
        ("bbox", _BBOX),
    ]
)


def _osm(*records: str) -> list[dict[str, str]]:
    return [{"property": "", "dataset": "OpenStreetMap", "record_id": r} for r in records]


def _square(x: float, y: float, clockwise: bool = False) -> shapely.Polygon:
    ring = [(x, y), (x + 0.002, y), (x + 0.002, y + 0.002), (x, y + 0.002)]
    return shapely.Polygon(ring[::-1] if clockwise else ring)


def _rows(features: list[tuple[str, list[dict[str, str]], Any, Any, shapely.Geometry]]) -> list:
    """Rows of (id, sources, a, b, geometry); a and b fill the type's own columns."""
    rows = []
    for fid, sources, a, b, geom in features:
        xmin, ymin, xmax, ymax = shapely.bounds(geom).tolist()
        bbox = {"xmin": xmin, "ymin": ymin, "xmax": xmax, "ymax": ymax}
        rows.append((fid, sources, a, b, shapely.to_wkb(geom), bbox))
    return rows


def _segments(highway: str) -> pa.Table:
    rows = _rows(
        [
            (
                "s1",
                _osm("w101@3"),
                "road",
                highway,
                shapely.LineString([(-88.16, 41.77), (-88.15, 41.78)]),
            ),
            (
                "s2",
                _osm("w102@1", "w103@2"),
                "road",
                "footway",
                shapely.LineString([(-88.15, 41.77), (-88.145, 41.775)]),
            ),
            (
                "s3",
                _osm("w104@1"),
                "rail",
                "standard_gauge",
                shapely.LineString([(-88.16, 41.78), (-88.15, 41.785)]),
            ),
            # Its bbox overlaps the box's southwest corner, but the line passes outside it.
            (
                "s4",
                _osm("w105@1"),
                "road",
                "service",
                shapely.LineString([(-88.175, 41.762), (-88.168, 41.755)]),
            ),
        ]
    )
    return pa.Table.from_pylist(
        [dict(zip(_SEGMENT.names, r, strict=False)) for r in rows], schema=_SEGMENT
    )


def _water() -> pa.Table:
    features = [
        (
            "pond",
            _osm("w201@1"),
            {"natural": "water", "water": "pond"},
            _square(-88.16, 41.77, clockwise=True),
        ),
        (
            "river_area",
            _osm("w202@1"),
            {"natural": "water", "water": "river"},
            _square(-88.155, 41.77),
        ),
        ("plain", _osm("r203@4"), {"natural": "water"}, _square(-88.15, 41.77)),
        ("basin", _osm("w204@1"), {"landuse": "basin"}, _square(-88.145, 41.77)),
        ("detention", _osm("w205@1"), {"basin": "detention"}, _square(-88.16, 41.775)),
        ("pool", _osm("w206@1"), {"leisure": "swimming_pool"}, _square(-88.155, 41.775)),
        (
            "stream",
            _osm("w207@1"),
            {"waterway": "stream"},
            shapely.LineString([(-88.16, 41.785), (-88.15, 41.786)]),
        ),
        ("spring", _osm("n208@1"), {"natural": "water"}, shapely.Point(-88.15, 41.78)),
        ("far_pond", _osm("w209@1"), {"natural": "water"}, _square(-87.0, 41.0)),
    ]
    rows = _rows([(fid, src, list(tags.items()), None, geom) for fid, src, tags, geom in features])
    return pa.Table.from_pylist(
        [
            {"id": fid, "sources": src, "source_tags": tags, "geometry": g, "bbox": bbox}
            for fid, src, tags, _, g, bbox in rows
        ],
        schema=_WATER,
    )


def _parquet(table: pa.Table) -> bytes:
    sink = io.BytesIO()
    pq.write_table(table, sink)
    return sink.getvalue()


@pytest.fixture
def stac(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Two releases in a local bucket, and a mock STAC host whose answers a test can change.

    Each release's index also lists a file far from the box and a collection row, neither
    of which exists, so a read that skipped the index's filters would fail.
    """
    answers: dict[str, Any] = {"/catalog.json": json.dumps({"latest": LATEST}).encode()}
    far = {"xmin": 10.0, "ymin": 10.0, "xmax": 11.0, "ymax": 11.0}
    near = {"xmin": -89.0, "ymin": 41.0, "xmax": -87.0, "ymax": 42.0}
    for release, highway in ((LATEST, "residential"), (OLDER, "tertiary")):
        index = []
        for theme, kind, table in (
            ("transportation", "segment", _segments(highway)),
            ("base", "water", _water()),
        ):
            path = f"{BUCKET}/{release}/theme={theme}/type={kind}/part-0.parquet"
            (tmp_path / path).parent.mkdir(parents=True)
            (tmp_path / path).write_bytes(_parquet(table))
            for name, bbox, row_type in (
                (path, near, "Feature"),
                (path.replace("part-0", "far"), far, "Feature"),
                (path.replace("part-0", "collection"), near, "Collection"),
            ):
                href = {"aws": {"alternate": {"s3": {"href": f"s3://{name}"}}}}
                index.append({"collection": kind, "type": row_type, "bbox": bbox, "assets": href})
        answers[f"/{release}/collections.parquet"] = _parquet(pa.Table.from_pylist(index))
    (tmp_path / BUCKET / "README").write_text("not a release")
    requests: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request.url.path)
        answer = answers.get(request.url.path, 404)
        return (
            httpx2.Response(answer)
            if isinstance(answer, int)
            else httpx2.Response(200, content=answer)
        )

    client = httpx2.Client(transport=httpx2.MockTransport(handler))
    monkeypatch.setattr(_transport, "_CLIENTS", {_transport._server(STAC): client})
    bucket = pafs.SubTreeFileSystem(str(tmp_path), pafs.LocalFileSystem())
    monkeypatch.setattr(_overture, "_filesystem", lambda: bucket)
    return {"answers": answers, "requests": requests}


def _fetch(osm_filter: str | tuple[str, ...], **kwargs: Any) -> dict[str, Any]:
    return tiny_osm.fetch(*BOX, osm_filter=osm_filter, source="overturemaps", **kwargs)


def _by_id(fc: dict[str, Any]) -> dict[str, dict[str, Any]]:
    assert fc["type"] == "FeatureCollection"
    return {f["id"]: f for f in fc["features"]}


def test_highway_reads_road_segments(stac: dict[str, Any]) -> None:
    features = _by_id(_fetch(OSMFilters.HIGHWAY))

    # s3 is rail, s4 does not touch the box.
    assert set(features) == {"s1", "s2"}
    assert features["s1"]["properties"] == {
        "highway": "residential",
        "osm_type": "way",
        "osm_id": 101,
        "overture_id": "s1",
    }
    # A segment Overture joined from two ways names no single OSM element.
    assert features["s2"]["properties"] == {"highway": "footway", "overture_id": "s2"}
    assert features["s1"]["geometry"]["type"] == "LineString"
    assert features["s1"]["geometry"]["coordinates"] == ((-88.16, 41.77), (-88.15, 41.78))


def test_water_body_applies_the_preset_tag_rules(stac: dict[str, Any]) -> None:
    features = _by_id(_fetch(OSMFilters.WATER_BODY))

    assert set(features) == {"pond", "plain", "basin", "detention"}
    assert features["pond"]["properties"] == {
        "natural": "water",
        "water": "pond",
        "osm_type": "way",
        "osm_id": 201,
        "overture_id": "pond",
    }
    assert features["plain"]["properties"]["osm_type"] == "relation"
    # The pond's shell was stored clockwise; RFC 7946 winds it counterclockwise.
    shell = shapely.LinearRing(features["pond"]["geometry"]["coordinates"][0])
    assert shell.is_ccw


def test_water_body_in_any_order_is_the_preset(stac: dict[str, Any]) -> None:
    assert _fetch(list(reversed(OSMFilters.WATER_BODY))) == _fetch(OSMFilters.WATER_BODY)


def test_include_nodes_keeps_points(stac: dict[str, Any]) -> None:
    features = _by_id(_fetch(OSMFilters.WATER_BODY, include_nodes=True))

    assert features["spring"]["geometry"] == {"type": "Point", "coordinates": (-88.15, 41.78)}
    assert features["spring"]["properties"]["osm_type"] == "node"


def test_waterway_reads_water_with_a_waterway_tag(stac: dict[str, Any]) -> None:
    assert set(_by_id(_fetch(OSMFilters.WATERWAY))) == {"stream"}


def test_latest_release_is_logged(stac: dict[str, Any]) -> None:
    with patch("tiny_osm._overture.logger") as log:
        features = _by_id(_fetch(OSMFilters.HIGHWAY))

    log.info.assert_called_once_with(f"reading Overture Maps release {LATEST}")
    log.warning.assert_not_called()
    assert stac["requests"] == ["/catalog.json", f"/{LATEST}/collections.parquet"]
    assert features["s1"]["properties"]["highway"] == "residential"


def test_pinned_release_skips_the_catalog(stac: dict[str, Any]) -> None:
    with patch("tiny_osm._overture.logger") as log:
        features = _by_id(_fetch(OSMFilters.HIGHWAY, release=OLDER))

    log.info.assert_called_once_with(f"reading Overture Maps release {OLDER}")
    assert stac["requests"] == [f"/{OLDER}/collections.parquet"]
    assert features["s1"]["properties"]["highway"] == "tertiary"


def test_catalog_failure_takes_the_newest_release_in_the_bucket(stac: dict[str, Any]) -> None:
    stac["answers"]["/catalog.json"] = 429
    expected = _fetch(OSMFilters.HIGHWAY, release=LATEST)

    with patch("tiny_osm._overture.logger") as log:
        assert _fetch(OSMFilters.HIGHWAY) == expected

    log.warning.assert_called_once()
    log.info.assert_called_once_with(f"reading Overture Maps release {LATEST}")


def test_index_failure_reads_the_type_folder(stac: dict[str, Any]) -> None:
    expected = _fetch(OSMFilters.WATER_BODY)
    stac["answers"][f"/{LATEST}/collections.parquet"] = 503

    with patch("tiny_osm._overture.logger") as log:
        assert _fetch(OSMFilters.WATER_BODY) == expected

    log.warning.assert_called_once()


@pytest.mark.parametrize("status", [404, 410])
def test_release_gone_raises(stac: dict[str, Any], status: int) -> None:
    stac["answers"][f"/{OLDER}/collections.parquet"] = status

    with pytest.raises(tiny_osm.OvertureError, match=f"{OLDER}.*{status}.*60 days"):
        _fetch(OSMFilters.HIGHWAY, release=OLDER)


def test_release_missing_from_the_bucket_raises(stac: dict[str, Any]) -> None:
    stac["answers"]["/2026-12-01.0/collections.parquet"] = 503

    with pytest.raises(tiny_osm.OvertureError, match=r"2026-12-01\.0.*60 days"):
        _fetch(OSMFilters.HIGHWAY, release="2026-12-01.0")


def test_no_file_over_the_box_returns_an_empty_collection(stac: dict[str, Any]) -> None:
    fc = tiny_osm.fetch(0.0, 0.0, 1.0, 1.0, OSMFilters.HIGHWAY, source="overturemaps")

    assert fc == {"type": "FeatureCollection", "features": []}


@pytest.mark.parametrize(
    "osm_filter",
    [
        '["amenity"="restaurant"]',
        (OSMFilters.HIGHWAY, OSMFilters.WATERWAY),
        OSMFilters.WATER_BODY[:2],
    ],
)
def test_other_filters_raise(osm_filter: str | tuple[str, ...]) -> None:
    with pytest.raises(tiny_osm.ValidationError, match="takes only"):
        _fetch(osm_filter)


@pytest.mark.parametrize(
    ("kwargs", "name"),
    [
        ({"servers": ["https://overpass-api.de/api/interpreter"]}, "servers"),
        ({"include_node_ids": True}, "include_node_ids"),
        ({"date": "2024-01-01"}, "date"),
        ({"cache_dir": "osm-cache"}, "cache_dir"),
    ],
)
def test_overpass_arguments_raise(kwargs: dict[str, Any], name: str) -> None:
    with pytest.raises(tiny_osm.ValidationError, match=f"does not take {name}"):
        _fetch(OSMFilters.HIGHWAY, **kwargs)


@pytest.mark.parametrize(
    "release", ["latest", "2026-12-16", "2026-12-16.0/../x", "\uff12\uff10\uff12\uff16-12-16.0"]
)
def test_malformed_release_raises(release: str) -> None:
    with pytest.raises(tiny_osm.ValidationError, match="release id"):
        _fetch(OSMFilters.HIGHWAY, release=release)


def test_release_with_overpass_raises() -> None:
    with pytest.raises(tiny_osm.ValidationError, match="release applies only"):
        tiny_osm.fetch(*BOX, osm_filter=OSMFilters.HIGHWAY, release=LATEST)


def test_unknown_source_raises() -> None:
    with pytest.raises(tiny_osm.ValidationError, match="source must be"):
        tiny_osm.fetch(*BOX, osm_filter=OSMFilters.HIGHWAY, source="osm")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("osm_filter", "tags", "expected"),
    [
        ('["k"]', {"k": "v"}, True),
        ('["k"]', {}, False),
        ('[!"k"]', {}, True),
        ('[!"k"]', {"k": "v"}, False),
        ('["k"="v"]', {"k": "v"}, True),
        ('["k"="v"]', {"k": "vv"}, False),
        ('["k"!="v"]', {}, True),
        ('["k"!="v"]', {"k": "v"}, False),
        ('["k"~"a|b"]', {"k": "xbx"}, True),
        ('["k"~"a|b"]', {}, False),
        ('["k"!~"a|b"]', {}, True),
        ('["k"!~"a|b"]', {"k": "a"}, False),
        ('["natural"="water"][!"water"]', {"natural": "water"}, True),
        ('["natural"="water"][!"water"]', {"natural": "water", "water": "pond"}, False),
    ],
)
def test_matches_reads_overpass_tag_clauses(
    osm_filter: str, tags: dict[str, str], expected: bool
) -> None:
    assert matches(osm_filter, tags) is expected
