"""Read the presets' features from Overture Maps' public GeoParquet release.

The release lookup and the file index follow overturemaps-py
(https://github.com/OvertureMaps/overturemaps-py), MIT License,
Copyright (c) 2023 Overture Maps Foundation.
"""

from __future__ import annotations

import functools
import io
import json
import re
from datetime import UTC, date, datetime
from typing import Any

try:
    import pyarrow as pa
    import pyarrow.compute as pc
    import pyarrow.dataset as ds
    import pyarrow.fs as pafs
    import pyarrow.parquet as pq
    import shapely
    from shapely import orient_polygons  # new in shapely 2.1
except ImportError as exc:
    msg = 'source="overturemaps" needs pyarrow and shapely: pip install "tiny-osm[overturemaps]"'
    raise ImportError(msg) from exc

from tiny_osm._logging import logger
from tiny_osm._query import OVERTURE_RELEASE
from tiny_osm._transport import get
from tiny_osm.exceptions import OvertureError

_CATALOG_URL = "https://stac.overturemaps.org/catalog.json"
_RELEASE_URL = "https://stac.overturemaps.org/{release}/catalog.json"
_INDEX_URL = "https://stac.overturemaps.org/{release}/collections.parquet"
_RELEASES = "overturemaps-us-west-2/release"
_RETENTION = 60  # days from a release's date until S3 starts deleting its files
_THEMES = {"segment": "transportation", "water": "base"}
_OSM_TYPES = {"n": "node", "w": "way", "r": "relation"}
# tiny-osm's own properties; an OSM tag of one of these names is dropped.
_RESERVED = {"osm_type", "osm_id", "overture_id"}
# One clause of an Overpass tag filter: ["k"], [!"k"], ["k"="v"], ["k"!="v"], ["k"~"v"], ["k"!~"v"].
_CLAUSE = re.compile(r'\[(!?)"([^"]+)"(?:(!?[=~])"([^"]*)")?\]')

Box = tuple[float, float, float, float]


def matches(osm_filter: str, tags: dict[str, str]) -> bool:
    """Whether *tags* pass every clause of *osm_filter*, as Overpass would match them."""
    for negated_key, key, op, value in _CLAUSE.findall(osm_filter):
        have = tags.get(key)
        if not op:
            hit = have is not None
        elif op.endswith("~"):
            hit = have is not None and re.search(value, have) is not None
        else:
            hit = have == value
        if hit == bool(negated_key or op.startswith("!")):
            return False
    return True


def _detail(exc: Exception) -> str:
    return str(exc).partition("\n")[0].strip() or type(exc).__name__


def _gone(exc: Exception) -> bool:
    """Whether *exc* is the failure an expired release gives.

    That is an index answer of 404 or 410, or a missing file or folder in the bucket.
    The index can answer so for a release still in the bucket.
    """
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return status in {404, 410} or isinstance(exc, FileNotFoundError)


def _overlaps(bbox: Box) -> pc.Expression:
    """Match rows whose ``bbox`` struct overlaps or touches *bbox* (west, south, east, north)."""
    west, south, east, north = bbox
    return (
        (pc.field("bbox", "xmin") <= east)
        & (pc.field("bbox", "xmax") >= west)
        & (pc.field("bbox", "ymin") <= north)
        & (pc.field("bbox", "ymax") >= south)
    )


def _filesystem() -> pafs.FileSystem:
    return pafs.S3FileSystem(anonymous=True, region="us-west-2")


def _latest_release() -> tuple[str, bool]:
    """Return the latest release, and whether the STAC catalog named it.

    Without the catalog, it returns the newest release folder in the bucket, which may
    still be uploading.
    """
    try:
        latest = json.loads(get(_CATALOG_URL))["latest"]
        if not isinstance(latest, str) or not OVERTURE_RELEASE.fullmatch(latest):
            msg = f"latest is not a release id: {latest!r}"
            raise ValueError(msg)
    except Exception as exc:  # noqa: BLE001 - any catalog failure falls back to the bucket
        logger.warning(f"Overture's STAC catalog failed ({_detail(exc)}); using the bucket's list")
    else:
        return latest, True
    names = [
        info.base_name
        for info in _filesystem().get_file_info(pafs.FileSelector(_RELEASES))
        if OVERTURE_RELEASE.fullmatch(info.base_name)
    ]
    newest = max(names, key=lambda name: (name.partition(".")[0], int(name.partition(".")[2])))
    return newest, False


def _listed(release: str) -> bool:
    """Whether the STAC catalog lists *release*; one it does not list may still be uploading."""
    try:
        links = json.loads(get(_CATALOG_URL))["links"]
        children = [link["href"] for link in links if link["rel"] == "child"]
    except Exception as exc:  # noqa: BLE001 - without the catalog, nothing vouches for the folder
        logger.warning(f"Overture's STAC catalog failed ({_detail(exc)})")
        return False
    return _RELEASE_URL.format(release=release) in children


def _recent(release: str) -> bool:
    """Whether *release* is too young for S3 to be deleting its files.

    The catalog lists a release until its last file is deleted, so only the age tells.
    """
    age = datetime.now(UTC).date() - date.fromisoformat(release.partition(".")[0])
    return age.days < _RETENTION


@functools.lru_cache(maxsize=8)
def _index(release: str) -> pa.Table:
    """Return the release's STAC file index, read once per process since it never changes."""
    return pq.read_table(io.BytesIO(get(_INDEX_URL.format(release=release))))


def _files(
    overture_type: str, bbox: Box, release: str, *, pinned: bool, named: bool
) -> str | list[str]:
    """Return the release's *overture_type* files that the STAC index places over *bbox*.

    Without the index, return the type's folder, whose every file footer is then read
    (about 10 s for road segments against 2 s), when the caller *pinned* the release or the
    catalog *named* it the latest; any other folder may be a partial upload. After an index
    answer of 404 or 410 the catalog must list a pinned release. A release that is no longer
    :func:`_recent` raises, since its folder may be partly deleted.
    """
    try:
        of_type = _index(release).filter(
            (pc.field("collection") == overture_type) & (pc.field("type") == "Feature")
        )
        if of_type.num_rows == 0:  # a renamed collection would read as an empty area
            msg = f"the index lists no {overture_type} files"
            raise ValueError(msg)
        rows = of_type.filter(_overlaps(bbox))
        return [
            assets["aws"]["alternate"]["s3"]["href"].removeprefix("s3://")
            for assets in rows.column("assets").to_pylist()
        ]
    except Exception as exc:
        if _gone(exc) and not (named or (pinned and _listed(release))):
            raise
        if not (pinned or named):
            msg = (
                f"the STAC catalog and index both failed ({_detail(exc)}); "
                "pass release= to read its files without them"
            )
            raise RuntimeError(msg) from exc
        if not _recent(release):
            msg = (
                f"the STAC index failed ({_detail(exc)}), and S3 may be deleting the files; "
                "Overture keeps a release public for about 60 days"
            )
            raise RuntimeError(msg) from exc
        logger.warning(f"Overture's STAC index failed ({_detail(exc)}); reading every file")
    return f"{_RELEASES}/{release}/theme={_THEMES[overture_type]}/type={overture_type}"


def _osm_ref(sources: list[dict[str, Any]] | None) -> dict[str, Any]:
    """Return ``osm_type`` and ``osm_id`` when one OSM element is the whole feature's source."""
    whole = [s for s in sources or [] if s and not s.get("property")]
    records = {str(s.get("record_id")).partition("@")[0] for s in whole}
    if len(records) != 1 or any(s.get("dataset") != "OpenStreetMap" for s in whole):
        return {}
    (record,) = records
    kind = _OSM_TYPES.get(record[:1])
    if kind is None or not (record[1:].isascii() and record[1:].isdigit()):
        return {}
    return {"osm_type": kind, "osm_id": int(record[1:])}


def _collection(
    table: pa.Table,
    overture_type: str,
    tags_column: str,
    osm_filters: list[str],
    *,
    bbox: Box,
    include_nodes: bool,
) -> dict[str, Any]:
    """Build the FeatureCollection dict from the rows *table* read."""
    geoms = shapely.from_wkb(table.column("geometry").to_numpy(zero_copy_only=False))
    # The row bbox only overlaps the box; Overpass returns features that touch it.
    keep = shapely.intersects(geoms, shapely.box(*bbox))
    if not include_nodes:
        keep &= shapely.get_dimensions(geoms) > 0
    geoms = orient_polygons(geoms)  # RFC 7946: shells counterclockwise
    ids = table.column("id").to_pylist()
    sources = table.column("sources").to_pylist()
    values = table.column(tags_column).to_pylist()

    features: list[dict[str, Any]] = []
    for i in keep.nonzero()[0]:
        if overture_type == "segment":
            tags = {"highway": values[i]}
        else:
            tags = {k: v for k, v in values[i] or [] if v is not None and k not in _RESERVED}
            if not any(matches(f, tags) for f in osm_filters):
                continue
        features.append(
            {
                "type": "Feature",
                "id": ids[i],
                "geometry": geoms[i].__geo_interface__,
                "properties": {**tags, **_osm_ref(sources[i]), "overture_id": ids[i]},
            }
        )
    return {"type": "FeatureCollection", "features": features}


def fetch(
    bbox: Box,
    overture_type: str,
    osm_filters: list[str],
    *,
    include_nodes: bool,
    release: str | None,
) -> dict[str, Any]:
    """Return the *overture_type* features over *bbox* as a GeoJSON FeatureCollection dict.

    ``segment`` gives road segments with their class as ``highway``; ``water`` gives the
    water features whose OSM tags pass one of *osm_filters*, with those tags.
    """
    tags_column = "class" if overture_type == "segment" else "source_tags"
    where = _overlaps(bbox)
    if overture_type == "segment":
        where &= pc.field("subtype") == "road"
    try:
        pinned, named = release is not None, False
        if release is None:
            release, named = _latest_release()
        logger.info(f"reading Overture Maps release {release}")
        source = _files(overture_type, bbox, release, pinned=pinned, named=named)
        if not source:
            return {"type": "FeatureCollection", "features": []}
        table = ds.dataset(source, filesystem=_filesystem(), format="parquet").to_table(
            filter=where, columns=["id", "sources", tags_column, "geometry"]
        )
        return _collection(
            table, overture_type, tags_column, osm_filters, bbox=bbox, include_nodes=include_nodes
        )
    except Exception as exc:
        msg = f"Overture Maps release {release or '(latest)'} could not be read: {_detail(exc)}"
        if _gone(exc):
            msg += "; Overture keeps a release public for about 60 days"
        raise OvertureError(msg) from exc
