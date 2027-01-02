"""Offline tests of ``fetch(..., source="overturemaps")``.

A mock STAC host serves the catalog and each release's file index, and a local folder
stands in for Overture's S3 bucket with small GeoParquet files.
"""

from __future__ import annotations

import io
import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import httpx2
import pyarrow as pa
import pyarrow.compute as pc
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
            # These run along the box's west and south edges.
            (
                "s7",
                _osm("w108@1"),
                "road",
                "service",
                shapely.LineString([(-88.17, 41.77), (-88.17, 41.78)]),
            ),
            (
                "s8",
                _osm("w109@1"),
                "road",
                "service",
                shapely.LineString([(-88.16, 41.76), (-88.15, 41.76)]),
            ),
            # It runs along the box's north edge.
            (
                "s5",
                _osm("w106@1"),
                "road",
                "residential",
                shapely.LineString([(-88.16, 41.79), (-88.15, 41.79)]),
            ),
            (
                "s6",
                [*_osm("w107@1"), {"property": "", "dataset": "Other", "record_id": "x1"}],
                "road",
                "secondary",
                shapely.LineString([(-88.165, 41.765), (-88.16, 41.765)]),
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
        (
            "basin",
            [{"property": "", "dataset": "Other", "record_id": "w204@1"}],
            {"landuse": "basin", "osm_type": "bogus", "osm_id": "1"},
            _square(-88.145, 41.77),
        ),
        (
            # A clockwise shell with a counterclockwise hole, beside a clockwise square.
            "holed",
            _osm("r210@1"),
            {"natural": "water", "water": "lake"},
            shapely.MultiPolygon(
                [
                    shapely.Polygon(
                        _square(-88.165, 41.78, clockwise=True).exterior.coords,
                        [
                            [
                                (-88.1645, 41.7805),
                                (-88.1635, 41.7805),
                                (-88.1635, 41.7815),
                                (-88.1645, 41.7815),
                            ]
                        ],
                    ),
                    _square(-88.165, 41.785, clockwise=True),
                ]
            ),
        ),
        ("edge_spring", _osm("n211@1"), {"natural": "water"}, shapely.Point(-88.14, 41.78)),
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


def _catalog(*releases: str) -> bytes:
    """Return a STAC catalog that lists *releases*, the last one as the latest."""
    links = [{"rel": "root", "href": f"{STAC}/catalog.json"}]
    links += [{"rel": "child", "href": f"{STAC}/{r}/catalog.json"} for r in releases]
    return json.dumps({"links": links, "latest": releases[-1]}).encode()


def _set_clock(monkeypatch: pytest.MonkeyPatch, *day: int) -> None:
    clock = Mock(wraps=datetime)
    clock.now.return_value = datetime(*day, tzinfo=UTC)
    monkeypatch.setattr(_overture, "datetime", clock)


@pytest.fixture
def stac(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Two releases in a local bucket, and a mock STAC host whose answers a test can change.

    The clock reads 2027-01-02, when both releases are under 60 days old.
    Each release's index also lists a file far from the box and a collection row, neither
    of which exists, so a read that skipped the index's filters would fail.
    """
    answers: dict[str, Any] = {"/catalog.json": _catalog(OLDER, LATEST)}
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
    _set_clock(monkeypatch, 2027, 1, 2)
    _overture._index.cache_clear()
    return {"answers": answers, "requests": requests}


def _fetch(osm_filter: str | tuple[str, ...], **kwargs: Any) -> dict[str, Any]:
    return tiny_osm.fetch(*BOX, osm_filter=osm_filter, source="overturemaps", **kwargs)


def _by_id(fc: dict[str, Any]) -> dict[str, dict[str, Any]]:
    assert fc["type"] == "FeatureCollection"
    return {f["id"]: f for f in fc["features"]}


def test_highway_reads_road_segments(stac: dict[str, Any]) -> None:
    features = _by_id(_fetch(OSMFilters.HIGHWAY))

    # s3 is rail, s4 does not touch the box, and s5, s7, and s8 lie on its edges.
    assert set(features) == {"s1", "s2", "s5", "s6", "s7", "s8"}
    assert features["s1"]["properties"] == {
        "highway": "residential",
        "osm_type": "way",
        "osm_id": 101,
        "overture_id": "s1",
    }
    # A segment Overture joined from two ways names no single OSM element.
    assert features["s2"]["properties"] == {"highway": "footway", "overture_id": "s2"}
    # Nor does one whose other part came from another dataset.
    assert features["s6"]["properties"] == {"highway": "secondary", "overture_id": "s6"}
    assert features["s1"]["geometry"]["type"] == "LineString"
    assert features["s1"]["geometry"]["coordinates"] == ((-88.16, 41.77), (-88.15, 41.78))


def test_water_body_applies_the_preset_tag_rules(stac: dict[str, Any]) -> None:
    features = _by_id(_fetch(OSMFilters.WATER_BODY))

    assert set(features) == {"pond", "plain", "basin", "detention", "holed"}
    assert features["pond"]["properties"] == {
        "natural": "water",
        "water": "pond",
        "osm_type": "way",
        "osm_id": 201,
        "overture_id": "pond",
    }
    assert features["plain"]["properties"]["osm_type"] == "relation"
    # OSM tags named like tiny-osm's own properties are dropped.
    assert features["basin"]["properties"] == {"landuse": "basin", "overture_id": "basin"}
    # Shells stored clockwise and holes counterclockwise come back as RFC 7946 winds them.
    assert shapely.LinearRing(features["pond"]["geometry"]["coordinates"][0]).is_ccw
    parts = features["holed"]["geometry"]["coordinates"]
    assert [[shapely.LinearRing(r).is_ccw for r in part] for part in parts] == [
        [True, False],
        [True],
    ]


def test_water_body_in_any_order_is_the_preset(stac: dict[str, Any]) -> None:
    assert _fetch(list(reversed(OSMFilters.WATER_BODY))) == _fetch(OSMFilters.WATER_BODY)


def test_include_nodes_keeps_points(stac: dict[str, Any]) -> None:
    features = _by_id(_fetch(OSMFilters.WATER_BODY, include_nodes=True))

    assert features["spring"]["geometry"] == {"type": "Point", "coordinates": (-88.15, 41.78)}
    assert features["spring"]["properties"]["osm_type"] == "node"
    # A point on the box's east edge counts as inside, as in Overpass.
    assert "edge_spring" in features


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


@pytest.mark.parametrize("catalog", [429, b'{"latest": null}', b"{}", b"not json"])
def test_catalog_failure_takes_the_newest_release_in_the_bucket(
    stac: dict[str, Any], catalog: int | bytes
) -> None:
    stac["answers"]["/catalog.json"] = catalog
    expected = _fetch(OSMFilters.HIGHWAY, release=LATEST)

    with patch("tiny_osm._overture.logger") as log:
        assert _fetch(OSMFilters.HIGHWAY) == expected

    log.warning.assert_called_once()
    log.info.assert_called_once_with(f"reading Overture Maps release {LATEST}")


@pytest.mark.parametrize("index", [503, "no collection column", "no water rows"])
def test_index_failure_reads_the_type_folder(stac: dict[str, Any], index: int | str) -> None:
    expected = _fetch(OSMFilters.WATER_BODY)
    _overture._index.cache_clear()
    url = f"/{LATEST}/collections.parquet"
    if index == "no collection column":
        index = _parquet(pa.table({"type": ["Feature"]}))
    elif index == "no water rows":
        # A renamed collection must not read as an empty area.
        full = pq.read_table(io.BytesIO(stac["answers"][url]))
        index = _parquet(full.filter(pc.field("collection") == "segment"))
    stac["answers"][url] = index

    with patch("tiny_osm._overture.logger") as log:
        assert _fetch(OSMFilters.WATER_BODY) == expected

    log.warning.assert_called_once()


def test_index_is_read_once_per_release(stac: dict[str, Any]) -> None:
    expected = _fetch(OSMFilters.HIGHWAY)
    _fetch(OSMFilters.WATER_BODY)
    # With the index cached, an unpinned call still succeeds through a later outage of the host.
    stac["answers"]["/catalog.json"] = 429
    stac["answers"][f"/{LATEST}/collections.parquet"] = 429

    assert _fetch(OSMFilters.HIGHWAY) == expected
    assert stac["requests"].count(f"/{LATEST}/collections.parquet") == 1


def test_pinned_release_survives_a_stac_outage(stac: dict[str, Any]) -> None:
    expected = _fetch(OSMFilters.HIGHWAY)
    _overture._index.cache_clear()
    stac["answers"]["/catalog.json"] = 429
    stac["answers"][f"/{LATEST}/collections.parquet"] = 429

    assert _fetch(OSMFilters.HIGHWAY, release=LATEST) == expected


def test_box_over_a_file_with_no_feature_in_it(stac: dict[str, Any]) -> None:
    fc = tiny_osm.fetch(-88.9, 41.1, -88.8, 41.2, OSMFilters.HIGHWAY, source="overturemaps")

    assert fc == {"type": "FeatureCollection", "features": []}


def test_get_gives_up_after_its_own_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Any] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.extensions["timeout"]["read"])
        return httpx2.Response(200, content=b"{}")

    client = httpx2.Client(transport=httpx2.MockTransport(handler))
    monkeypatch.setattr(_transport, "_CLIENTS", {_transport._server(STAC): client})

    assert _transport.get(f"{STAC}/catalog.json") == b"{}"
    assert seen == [30]


@pytest.mark.parametrize(
    ("sources", "expected"),
    [
        (
            [
                *_osm("w101@3"),
                {"property": "/properties/names", "dataset": "Other", "record_id": "n"},
            ],
            {"osm_type": "way", "osm_id": 101},
        ),
        (None, {}),
        ([], {}),
        ([None], {}),
        (_osm("w²@1"), {}),
    ],
)
def test_osm_ref_reads_the_whole_feature_source(
    sources: list[dict[str, str]] | None, expected: dict[str, Any]
) -> None:
    assert _overture._osm_ref(sources) == expected


def test_catalog_and_index_failure_raises(stac: dict[str, Any]) -> None:
    # The newest folder in the bucket may be a release still uploading.
    stac["answers"]["/catalog.json"] = 429
    stac["answers"][f"/{LATEST}/collections.parquet"] = 429

    with pytest.raises(tiny_osm.OvertureError, match=f"{LATEST}.*both failed.*release="):
        _fetch(OSMFilters.HIGHWAY)


def test_unreadable_rows_raise_overture_error(
    stac: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def corrupt(_: object) -> None:
        raise shapely.errors.GEOSException("ParseException: invalid WKB")

    monkeypatch.setattr(shapely, "from_wkb", corrupt)

    with pytest.raises(tiny_osm.OvertureError, match="invalid WKB"):
        _fetch(OSMFilters.HIGHWAY)


@pytest.mark.parametrize("missing", ["pyarrow", "shapely", "shapely 2.0"])
def test_missing_extra_raises_import_error(monkeypatch: pytest.MonkeyPatch, missing: str) -> None:
    if missing == "pyarrow":
        for name in (
            "pyarrow",
            "pyarrow.compute",
            "pyarrow.dataset",
            "pyarrow.fs",
            "pyarrow.parquet",
        ):
            monkeypatch.setitem(sys.modules, name, None)
    elif missing == "shapely":
        monkeypatch.setitem(sys.modules, "shapely", None)
    else:
        monkeypatch.delattr(shapely, "orient_polygons")
    monkeypatch.delitem(sys.modules, "tiny_osm._overture")
    monkeypatch.delattr(tiny_osm, "_overture")

    with pytest.raises(ImportError, match=r"tiny-osm\[overturemaps\]"):
        _fetch(OSMFilters.HIGHWAY)


def test_import_loads_neither_pyarrow_nor_shapely() -> None:
    code = "import sys, tiny_osm; print([m for m in ('pyarrow', 'shapely') if m in sys.modules])"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)

    assert out.stdout.strip() == "[]"


def test_bucket_is_read_anonymously_in_its_region() -> None:
    fs = _overture._filesystem()

    assert isinstance(fs, pafs.S3FileSystem)
    settings = fs.__reduce__()[1][0]
    assert (settings["anonymous"], settings["region"]) == (True, "us-west-2")


@pytest.mark.parametrize("status", [404, 410])
@pytest.mark.parametrize("release", [None, OLDER])
def test_index_gone_reads_the_folder_of_a_listed_release(
    stac: dict[str, Any], release: str | None, status: int
) -> None:
    expected = _fetch(OSMFilters.HIGHWAY, release=release)
    _overture._index.cache_clear()
    stac["answers"][f"/{release or LATEST}/collections.parquet"] = status
    stac["requests"].clear()

    with patch("tiny_osm._overture.logger") as log:
        assert _fetch(OSMFilters.HIGHWAY, release=release) == expected

    assert stac["requests"].count("/catalog.json") == 1
    log.warning.assert_called_once()
    assert str(status) in log.warning.call_args.args[0]


@pytest.mark.parametrize(
    "catalog",
    [
        _catalog(LATEST),
        _catalog(OLDER, LATEST).replace(b"child", b"related"),
        429,
        b"{}",
    ],
)
def test_index_gone_raises_unless_the_catalog_lists_the_release(
    stac: dict[str, Any], catalog: int | bytes
) -> None:
    # The bucket still has files of it, which may be a partial upload.
    stac["answers"]["/catalog.json"] = catalog
    stac["answers"][f"/{OLDER}/collections.parquet"] = 410

    with pytest.raises(tiny_osm.OvertureError, match=f"{OLDER}.*410.*60 days"):
        _fetch(OSMFilters.HIGHWAY, release=OLDER)


@pytest.mark.parametrize("age", [59, 60])
@pytest.mark.parametrize("index", [410, 429, 503, b"not parquet"])
@pytest.mark.parametrize("release", [None, OLDER])
def test_index_failure_raises_from_60_days_on(
    stac: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    release: str | None,
    index: int | bytes,
    age: int,
) -> None:
    # The catalog lists a release until its last file is deleted.
    _set_clock(monkeypatch, 2027, 1, age - 43)  # OLDER is from 2026-11-18
    stac["answers"]["/catalog.json"] = _catalog(OLDER)
    stac["answers"][f"/{OLDER}/collections.parquet"] = index

    if age == 60:
        with pytest.raises(tiny_osm.OvertureError, match=f"{OLDER}.*index failed.*60 days"):
            _fetch(OSMFilters.HIGHWAY, release=release)
    else:
        assert _fetch(OSMFilters.HIGHWAY, release=release)["features"]


def test_index_gone_and_folder_missing_raises(stac: dict[str, Any]) -> None:
    stac["answers"]["/catalog.json"] = _catalog("2026-12-01.0", LATEST)
    stac["answers"]["/2026-12-01.0/collections.parquet"] = 410

    with pytest.raises(tiny_osm.OvertureError, match=r"2026-12-01\.0/.*type=segment.*60 days"):
        _fetch(OSMFilters.HIGHWAY, release="2026-12-01.0")


def test_catalog_failure_and_index_gone_raises(stac: dict[str, Any]) -> None:
    # The newest folder in the bucket may be a release still uploading.
    stac["answers"]["/catalog.json"] = 429
    stac["answers"][f"/{LATEST}/collections.parquet"] = 410

    with pytest.raises(tiny_osm.OvertureError, match=f"{LATEST}.*410"):
        _fetch(OSMFilters.HIGHWAY)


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


@pytest.mark.parametrize("source", ["overpass", "overturemaps"])
def test_arguments_are_checked_before_the_filter(source: str) -> None:
    with pytest.raises(tiny_osm.ValidationError, match="servers"):
        tiny_osm.fetch(*BOX, osm_filter=None, servers=[], source=source)  # type: ignore[arg-type]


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
