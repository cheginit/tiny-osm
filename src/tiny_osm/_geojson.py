"""Convert Overpass API responses into GeoJSON Features.

The Overpass queries built by :mod:`tiny_osm._query` use ``out geom`` (``out tags
geom`` for ways without node ids), so every way and every relation member already
carries its lat/lon coordinates inline - no secondary node-ID lookup is needed.

This module turns that raw response stream into a valid GeoJSON
``FeatureCollection`` dict that can be fed directly to
``geopandas.GeoDataFrame.from_features`` without any post-processing.
Responses from multiple tile/layer queries are deduplicated by
``(type, id)`` in a single pass, so callers can pass the full list of
per-query responses straight through.

Geometry rules
--------------
* ``node`` elements become ``Point`` features **only if they carry tags**.
  Untagged nodes that appear in Overpass responses are orphan geometry
  primitives and are silently dropped.
* ``way`` elements become ``LineString`` features, unless the way is
  closed and its tags mark it as an area (see :func:`_is_area`) - in
  which case it becomes a ``Polygon``.
* ``relation`` elements become ``Polygon`` or ``MultiPolygon`` features
  **only when ``type=multipolygon`` or ``type=boundary``**, whose ``outer`` and
  ``inner`` member ways bound an area.  Other relation types (routes, waterways,
  turn restrictions, …) are silently dropped.
* A way or relation whose longitudes jump by more than 180 degrees crosses the
  antimeridian and is cut there into a ``MultiLineString`` or ``MultiPolygon``
  (RFC 7946 section 3.1.9).
"""

# pyright: reportPrivateUsage=false, reportUnusedFunction=false, reportUnusedClass=false

from __future__ import annotations

from itertools import pairwise
from typing import Any, TypeGuard

from tiny_osm._antimeridian import (
    _HALF_TURN,
    _cut_meridian,
    _cut_polygons,
    _cut_way,
    _east_of_180,
    _jumps,
)
from tiny_osm._fill import _EvenOdd, _node, _polygon_geometry
from tiny_osm._grid import _grid_way, _is_closed, _Ring
from tiny_osm._logging import logger
from tiny_osm._stitch import _assemble_rings, _odd_edges

__all__ = ["FeatureMerger", "elements_to_features"]


# How each key marks a closed way as an area: every value ("all"), only the listed values
# ("whitelist"), or every value but the listed ones ("blacklist"). From the
# polygon-features table that Overpass turbo and osmtogeojson use
# (github.com/tyrasd/osm-polygon-features), plus ``water`` and ``basin``, which tag water
# areas without ``natural`` or ``landuse``.
_POLYGON_RULES: dict[str, tuple[str, frozenset[str]]] = {
    **dict.fromkeys(
        (
            "amenity",
            "area",
            "area:highway",
            "basin",
            "boundary",
            "building",
            "building:part",
            "craft",
            "golf",
            "historic",
            "indoor",
            "landuse",
            "leisure",
            "military",
            "office",
            "place",
            "public_transport",
            "ruins",
            "shop",
            "tourism",
            "water",
        ),
        ("all", frozenset()),
    ),
    "aeroway": ("blacklist", frozenset({"taxiway"})),
    "barrier": (
        "whitelist",
        frozenset({"city_wall", "ditch", "hedge", "retaining_wall", "wall", "spikes"}),
    ),
    "highway": ("whitelist", frozenset({"services", "rest_area", "escape", "elevator"})),
    "man_made": ("blacklist", frozenset({"cutline", "embankment", "pipeline"})),
    "natural": ("blacklist", frozenset({"coastline", "cliff", "ridge", "arete", "tree_row"})),
    "power": ("whitelist", frozenset({"plant", "substation", "generator", "transformer"})),
    "railway": ("whitelist", frozenset({"station", "turntable", "roundhouse", "platform"})),
    "waterway": ("whitelist", frozenset({"riverbank", "dock", "boatyard", "dam"})),
}


def _is_area(tags: dict[str, str]) -> bool:
    """Return ``True`` if a closed way's tags imply a polygon geometry.

    ``area=no`` makes it a line; otherwise any tag that ``_POLYGON_RULES`` counts makes
    it a polygon, and a way with none stays a line.  A tag set to ``no`` counts for
    nothing, as in osmtogeojson.
    """
    if tags.get("area") == "no":
        return False
    for key, value in tags.items():
        if value != "no" and (rule := _POLYGON_RULES.get(key)) is not None:
            kind, values = rule
            if kind == "all" or (value in values) == (kind == "whitelist"):
                return True
    return False


_NUMBERS = (int, float)


def _is_point(p: Any) -> TypeGuard[dict[str, Any]]:
    """Return ``True`` for a node location inside WGS84's range; NaN fails both tests."""
    try:
        lon, lat = p["lon"], p["lat"]
    except (TypeError, KeyError):
        return False
    # type() keeps out booleans and every non-number before the range test.
    return (
        type(lon) in _NUMBERS and type(lat) in _NUMBERS and -180 <= lon <= 180 and -90 <= lat <= 90
    )


def _coords_from_geometry(geom: list[dict[str, float] | None]) -> list[list[float]]:
    """Convert Overpass ``[{lat, lon}, ...]`` to GeoJSON ``[[lon, lat], ...]``.

    Overpass sends ``null`` for a node it does not hold; such a geometry is incomplete,
    so it converts to no coordinates and its element or member is dropped. So does one
    with a coordinate outside WGS84's range, NaN included.
    """
    coords = [[p["lon"], p["lat"]] for p in geom if _is_point(p)]
    if len(coords) < len(geom):
        logger.debug("dropping a geometry with missing or invalid nodes")
        return []
    return coords


def _make_feature(
    osm_type: str,
    osm_id: int,
    geometry: dict[str, Any],
    tags: dict[str, str],
) -> dict[str, Any]:
    """Assemble a GeoJSON Feature.

    The ``id`` is a string of the form ``"way/12345"`` so that identifiers
    remain unique across node/way/relation spaces.  Tags go directly into
    ``properties``; an ``osm_type`` key is added so downstream code can
    tell node-Points from way-LineStrings even after flattening into a
    GeoDataFrame.  ``osm_type`` and ``osm_id`` win over OSM tags of the same name.
    """
    return {
        "type": "Feature",
        "id": f"{osm_type}/{osm_id}",
        "geometry": geometry,
        # osm_nodes is reserved for include_node_ids, so an OSM tag of that name is dropped.
        "properties": {
            **{k: v for k, v in tags.items() if k != "osm_nodes"},
            "osm_type": osm_type,
            "osm_id": osm_id,
        },
    }


def _node_to_feature(node: dict[str, Any]) -> dict[str, Any] | None:
    tags = node.get("tags")
    if not tags:
        return None  # orphan member node - drop
    if not _is_point(node):
        return None
    return _make_feature(
        "node",
        node["id"],
        {"type": "Point", "coordinates": [node["lon"], node["lat"]]},
        tags,
    )


def _signed_area(ring: list[list[float]]) -> float:
    """Shoelace area of a closed ring, positive when it runs counterclockwise."""
    # Relative to the first vertex: products of raw lon/lat cancel below ~1e-12 deg².
    ox, oy = ring[0]
    terms = ((x0 - ox) * (y1 - oy) - (x1 - ox) * (y0 - oy) for (x0, y0), (x1, y1) in pairwise(ring))
    return sum(terms) / 2


def _wound(rings: list[list[list[float]]]) -> list[list[list[float]]]:
    """Polygon rings in RFC 7946 order: the shell counterclockwise, holes clockwise."""
    return [
        ring if (_signed_area(ring) > 0) == (i == 0) else ring[::-1] for i, ring in enumerate(rings)
    ]


def _way_to_feature(way: dict[str, Any], *, node_ids: bool = False) -> dict[str, Any] | None:
    tags = way.get("tags") or {}
    geometry = way.get("geometry")
    if not geometry:
        return None  # way outside queried bbox or otherwise empty

    coords = _coords_from_geometry(geometry)
    if len(coords) < 2:
        return None

    area = _is_closed(coords) and _is_area(tags)
    if _jumps(coords, 180) and (not area or _cut_meridian([_grid_way(coords)]) is not None):
        # The cut adds coordinates that no node holds, so the feature gets no node ids.
        shape = _cut_way(coords, way["id"], area=area)
        return None if shape is None else _make_feature("way", way["id"], shape, tags)
    if area:
        shape = {"type": "Polygon", "coordinates": _wound([coords])}
    else:
        shape = {"type": "LineString", "coordinates": coords}
    feature = _make_feature("way", way["id"], shape, tags)
    nodes = way.get("nodes")
    if (
        not node_ids
        or not isinstance(nodes, list)
        or len(nodes) != len(geometry)  # pyright: ignore[reportUnknownArgumentType]
        or not all(type(n) is int for n in nodes)  # pyright: ignore[reportUnknownVariableType]
    ):
        return feature
    ids: list[int] = list(nodes)  # pyright: ignore[reportUnknownArgumentType]
    # Winding can reverse a Polygon's ring, and the ids follow its coordinates.
    if area and shape["coordinates"][0] != coords:
        ids.reverse()
    feature["properties"]["osm_nodes"] = ids
    return feature


# Relation types whose outer and inner member ways bound an area.
_AREA_RELATIONS = frozenset({"multipolygon", "boundary"})


def _relation_ways(relation: dict[str, Any]) -> tuple[list[_Ring], list[_Ring]]:
    """The outer and inner member ways of an area relation on the grid; none for other relations."""
    if (relation.get("tags") or {}).get("type") not in _AREA_RELATIONS:
        return [], []
    ways: dict[str, list[_Ring]] = {"outer": [], "inner": []}
    for member in relation.get("members", []):
        if member.get("type") != "way":
            continue
        member_geom = member.get("geometry")
        if not member_geom:
            continue
        coords = _coords_from_geometry(member_geom)
        if len(coords) < 2:
            continue
        # Members without an explicit role default to "outer" - matches the
        # osmnx + JOSM convention for legacy relations.
        role = member.get("role") or "outer"
        if role in ways:
            ways[role].append(_grid_way(coords))
        else:
            logger.debug(f"relation {relation['id']}: ignoring member with role {role!r}")

    outer, inner = _east_of_180(ways["outer"], ways["inner"])
    return outer, inner


def _relation_fill(relation: dict[str, Any]) -> _EvenOdd | None:
    """The even-odd fill of an area relation's rings; None when it has no outer ring.

    Outer ways whose every edge cancels by parity fill nothing, which is a fill all the same.

    The ways of each role are noded (see `_node`) unless their rings hold each of their
    edges once and no vertex of a role lies inside an edge of that role, when noding would
    change nothing.
    """
    outer_ways, inner_ways = _relation_ways(relation)
    outers = _assemble_rings(outer_ways, log=False)
    inners = _assemble_rings(inner_ways, log=False)
    if all(
        sum(len(ring) - 1 for ring in rings) == sum(len(way) - 1 for way in ways)
        for rings, ways in ((outers, outer_ways), (inners, inner_ways))
    ):
        if not outers:
            return None
        fill = _EvenOdd(outers, inners, relation["id"], noded=False)
        if not fill.renode:
            return fill
    n = len(outer_ways)
    noded, apart = _node([*outer_ways, *inner_ways], n)
    outers = _assemble_rings(noded[:n], relation["id"], "outer")
    if not outers:
        cancels = not _odd_edges(noded[:n]) and any(len(set(way)) > 1 for way in outer_ways)
        return _EvenOdd([], [], relation["id"]) if cancels else None
    inners = _assemble_rings(noded[n:], relation["id"], "inner")
    return _EvenOdd(outers, inners, relation["id"], apart=apart)


def _relation_to_feature(relation: dict[str, Any]) -> dict[str, Any] | None:
    tags = relation.get("tags") or {}
    if (fill := _relation_fill(relation)) is None:
        return None
    polygons = fill.polygons()
    if polygons and any(box[1] > _HALF_TURN for box in fill.boxes):
        polygons = _cut_polygons([ring for polygon in polygons for ring in polygon], relation["id"])
    geometry = _polygon_geometry(polygons)
    return None if geometry is None else _make_feature("relation", relation["id"], geometry, tags)


def _incomplete_ways(element: dict[str, Any]) -> int:
    """Count the way, or a relation's ring member ways, with no geometry or a ``null`` node."""
    if element.get("type") == "way":
        geometries = [element.get("geometry")]
    else:
        geometries = [
            m.get("geometry")
            for m in element.get("members", [])
            if m.get("type") == "way" and (m.get("role") or "outer") in ("outer", "inner")
        ]
    return sum(not geom or not all(map(_is_point, geom)) for geom in geometries)


def _element_to_feature(
    element: dict[str, Any], *, node_ids: bool = False
) -> dict[str, Any] | None:
    """Dispatch a single OSM element to its type-specific converter."""
    el_type = element.get("type")
    if el_type == "node":
        return _node_to_feature(element)
    if el_type == "way":
        return _way_to_feature(element, node_ids=node_ids)
    if el_type == "relation":
        return _relation_to_feature(element)
    return None


class FeatureMerger:
    """Convert Overpass responses one at a time into one deduplicated FeatureCollection.

    Elements are deduplicated by ``(type, id)`` across all responses, so the same way
    appearing in two tile responses is emitted once, at its first position. Each response
    is converted as it is added, so the caller can drop it right away. With *node_ids*,
    each way feature lists its node ids in ``osm_nodes``.
    """

    def __init__(self, *, node_ids: bool = False) -> None:
        self._node_ids = node_ids
        # Per element, the incomplete-way count and feature of its best copy so far, or
        # None while no copy converts.  A complete relation whose outer rings fill nothing
        # keeps the feature None.
        self._best: dict[tuple[str, int], tuple[int, dict[str, Any] | None] | None] = {}

    def add(self, response: dict[str, Any]) -> None:
        """Convert and merge one Overpass response."""
        if remark := response.get("remark"):
            logger.warning(f"Overpass remarked: {remark!r}")
        for el in response.get("elements", []):
            key = (el["type"], el["id"])
            # Copies from other tiles or mirrors can differ at an extract's edge: the copy
            # with the fewest incomplete ring ways that still converts wins, the first on
            # a tie.  A complete relation with an outer ring, or whose outer edges all
            # cancel by parity, wins even when it fills nothing.
            incomplete = _incomplete_ways(el)
            best = self._best.get(key)
            if best is not None and best[0] <= incomplete:
                continue
            feature = _element_to_feature(el, node_ids=self._node_ids)
            if feature is not None or (
                incomplete == 0 and el["type"] == "relation" and _relation_fill(el) is not None
            ):
                self._best[key] = (incomplete, feature)
            else:
                self._best.setdefault(key, None)

    def collection(self) -> dict[str, Any]:
        """Return the merged GeoJSON FeatureCollection dict."""
        features = [best[1] for best in self._best.values() if best and best[1]]
        return {"type": "FeatureCollection", "features": features}


def elements_to_features(responses: list[dict[str, Any]]) -> dict[str, Any]:
    """Convert Overpass responses into a GeoJSON FeatureCollection dict.

    Elements are deduplicated by ``(type, id)`` across all responses (see
    :class:`FeatureMerger`).  Any ``remark`` field present in a response is surfaced via
    the logger.  Orphan member nodes (nodes without tags) and relations other than
    ``type=multipolygon`` and ``type=boundary`` are silently dropped.  The returned dict
    is a valid GeoJSON FeatureCollection:

    >>> fc = elements_to_features(responses)
    >>> import geopandas as gpd
    >>> gdf = gpd.GeoDataFrame.from_features(fc["features"], crs="EPSG:4326")
    """
    merger = FeatureMerger()
    for resp in responses:
        merger.add(resp)
    return merger.collection()
