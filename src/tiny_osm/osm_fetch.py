"""Fetch OpenStreetMap data for a bounding box as a GeoJSON FeatureCollection.

Large bounding boxes are automatically subdivided into tiles and fetched
sequentially via the Overpass API.  Responses from every tile are merged,
deduplicated by ``(type, id)``, and converted to valid GeoJSON.
"""

from __future__ import annotations

import datetime as dt
import os
from collections.abc import Sequence
from typing import Any

from tiny_osm import _cache
from tiny_osm._geojson import FeatureMerger
from tiny_osm._query import build_overpass_query, overpass_date, subdivide_bbox, validate_bbox
from tiny_osm._transport import fetch_one_query, redact, resolve_servers
from tiny_osm.exceptions import OverpassError

__all__ = ["OSMFilters", "fetch"]


class OSMFilters:
    """Predefined Overpass QL tag-filter strings for :func:`fetch`.

    Each attribute is a valid ``osm_filter`` value: either a single string
    or a tuple of strings (which :func:`fetch` sends as one query matching any
    of them).  Any other Overpass QL tag-filter string works too.
    """

    HIGHWAY: str = (
        '["highway"]["area"!~"yes"]'
        '["highway"!~"abandoned|construction|no|planned|platform|proposed|'
        'raceway|razed|rest_area|services"]'
    )
    WATERWAY: str = '["waterway"]'
    WATER_BODY: tuple[str, ...] = (
        '["natural"="water"]["water"~"basin|pond|reservoir|detention|retention|lake|lagoon"]',
        '["natural"="water"][!"water"]',
        '["landuse"="basin"]',
        '["basin"~"retention|detention|infiltration|stormwater"]',
    )


def fetch(
    left: float,
    bottom: float,
    right: float,
    top: float,
    osm_filter: str | Sequence[str],
    *,
    servers: Sequence[str] | None = None,
    include_nodes: bool = False,
    include_node_ids: bool = False,
    date: str | dt.date | None = None,
    cache_dir: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Fetch OSM data within a bounding box as a GeoJSON FeatureCollection.

    Large bounding boxes are automatically subdivided into tiles and fetched
    across rotating Overpass mirrors with retries.  The response is returned
    as a valid GeoJSON ``FeatureCollection`` dict that can be fed directly
    to ``geopandas`` with no post-processing.

    Parameters
    ----------
    left, bottom, right, top : float
        Bounding box coordinates in WGS84 (EPSG:4326).
    osm_filter : str or sequence of str
        Overpass QL tag-filter string(s) selecting which features to fetch.
        Use a member of :class:`OSMFilters` for the built-in presets
        (``OSMFilters.HIGHWAY``, ``OSMFilters.WATERWAY``,
        ``OSMFilters.WATER_BODY``) or pass any valid Overpass QL tag-filter
        (e.g. ``'["amenity"="restaurant"]'``).  A sequence selects the
        features any of its filters match, in one query per tile.
    servers : sequence of str, optional
        Overpass interpreter URLs to try, in order.  Defaults to the
        comma-separated URLs in the ``TINY_OSM_SERVERS`` environment variable
        when it is set, otherwise to overpass-api.de and
        overpass.private.coffee.
    include_nodes : bool, optional
        Also fetch tagged nodes that match the filter, as ``Point`` features.
        Defaults to ``False``: ways and relations only, so the presets return no
        crossings, signals, or other features mapped as a single node.  Shops and
        restaurants are mostly mapped that way and need ``True``.
    include_node_ids : bool, optional
        Add ``osm_nodes``, the way's OSM node ids in order, to the properties of
        every feature built from a way.  Ways that share a node id meet there, so
        a street or waterway network can be built from them without matching
        coordinates.  Defaults to ``False``.
    date : str, datetime.date, or datetime.datetime, optional
        Fetch OSM as it stood at this time, for a result that does not change
        between runs.  A string is ISO 8601 (``"2024-01-01"`` or
        ``"2024-01-01T12:00:00Z"``), a time without a zone is UTC, and a date
        means its midnight.  Overpass holds history from 2012-09-12 06:55 UTC on.
        Defaults to the current data.  History queries run slower on the
        servers.
    cache_dir : str or path-like, optional
        Directory that keeps each query's answer, so a repeated query to the
        same servers skips them; a different ``servers`` list fetches again.
        Defaults to the ``TINY_OSM_CACHE_DIR`` environment variable when it is
        set, otherwise no cache.  Entries never expire: pair the
        cache with ``date`` for answers that cannot go stale, or delete the
        directory to refresh it.

    Returns
    -------
    dict[str, Any]
        A GeoJSON FeatureCollection dict, ``{"type": "FeatureCollection",
        "features": [...]}``, where every feature has an ``osm_type`` and
        ``osm_id`` in its ``properties`` alongside the OSM tags.

    Raises
    ------
    ValidationError
        If the bounding box is invalid, ``servers`` is empty, a server is not an
        http or https URL, ``date`` is malformed, before 2012-09-12 06:55 UTC, or
        in the future, or ``cache_dir`` is empty. It subclasses ``ValueError``.
    OverpassError
        If all Overpass mirrors fail to return a response.
    OSError
        If ``cache_dir`` cannot be created or written.

    Examples
    --------
    Fetch highway features using a preset:

    >>> import geopandas as gpd
    >>> fc = fetch(-97.75, 30.25, -97.70, 30.30, osm_filter=OSMFilters.HIGHWAY)
    >>> gdf = gpd.GeoDataFrame.from_features(fc, crs=4326)

    Fetch point-mapped features with a custom Overpass filter:

    >>> fc = fetch(
    ...     -97.75, 30.25, -97.70, 30.30, osm_filter='["amenity"="restaurant"]', include_nodes=True
    ... )
    """
    validate_bbox(left, bottom, right, top)
    servers = resolve_servers(servers)
    stamp = None if date is None else overpass_date(date)
    cache = _cache.resolve_cache_dir(cache_dir)
    if cache is not None:
        cache.mkdir(parents=True, exist_ok=True)

    # One query per tile covers every filter; a sorted list keys the cache in any order.
    filters = sorted({osm_filter} if isinstance(osm_filter, str) else set(osm_filter))
    tiles = subdivide_bbox(left, bottom, right, top) if filters else []
    queries = [
        build_overpass_query(
            *tile, filters, include_nodes=include_nodes, node_ids=include_node_ids, date=stamp
        )
        for tile in tiles
    ]

    merger = FeatureMerger(node_ids=include_node_ids)
    for query in queries:
        cache_key = None if cache is None else _cache.key(servers, query)
        data = None if cache is None or cache_key is None else _cache.load(cache, cache_key)
        if data is None:
            try:
                data = fetch_one_query(query, servers)
            except Exception as exc:
                raise OverpassError(
                    redact(str(exc).partition("\n")[0].strip()) or type(exc).__name__
                ) from exc
            if cache is not None and cache_key is not None:
                _cache.save(cache, cache_key, data)
        merger.add(data)

    return merger.collection()
