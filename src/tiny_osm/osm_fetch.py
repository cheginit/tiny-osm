"""Fetch OpenStreetMap data for a bounding box as a GeoJSON FeatureCollection.

Large bounding boxes are automatically subdivided into tiles and fetched
sequentially via the Overpass API.  Responses from every tile are merged,
deduplicated by ``(type, id)``, and converted to valid GeoJSON.  With
``source="overturemaps"`` the presets come from Overture Maps' GeoParquet release.
"""

from __future__ import annotations

import datetime as dt
import os
from collections.abc import Sequence
from typing import Any, Literal

from tiny_osm import _cache
from tiny_osm._geojson import FeatureMerger
from tiny_osm._query import (
    OVERTURE_RELEASE,
    build_overpass_query,
    overpass_date,
    subdivide_bbox,
    validate_bbox,
)
from tiny_osm._transport import fetch_one_query, redact, resolve_servers
from tiny_osm.exceptions import OverpassError, ValidationError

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


def _overture_args(
    osm_filter: str | Sequence[str],
    release: str | None,
    *,
    servers: Sequence[str] | None,
    include_node_ids: bool,
    date: str | dt.date | None,
    cache_dir: str | os.PathLike[str] | None,
) -> tuple[str, list[str]]:
    """Return the Overture type and the filters for *osm_filter*, after checking the rest."""
    given = [
        name
        for name, value in (
            ("servers", servers),
            ("include_node_ids", include_node_ids or None),
            ("date", date),
            ("cache_dir", cache_dir),
        )
        if value is not None
    ]
    if given:
        msg = f'source="overturemaps" does not take {", ".join(given)}'
        raise ValidationError(msg)
    if release is not None and not OVERTURE_RELEASE.fullmatch(str(release)):
        msg = f'release must be an Overture release id such as "2026-12-16.0", got {release!r}'
        raise ValidationError(msg)
    filters = sorted({osm_filter} if isinstance(osm_filter, str) else set(osm_filter))
    if filters == [OSMFilters.HIGHWAY]:
        return "segment", filters
    if filters in (sorted(OSMFilters.WATER_BODY), [OSMFilters.WATERWAY]):
        return "water", filters
    msg = (
        'source="overturemaps" takes only OSMFilters.HIGHWAY, OSMFilters.WATERWAY, '
        "or OSMFilters.WATER_BODY"
    )
    raise ValidationError(msg)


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
    source: Literal["overpass", "overturemaps"] = "overpass",
    release: str | None = None,
) -> dict[str, Any]:
    """Fetch OSM data within a bounding box as a GeoJSON FeatureCollection.

    Large bounding boxes are automatically subdivided into tiles and fetched
    across rotating Overpass mirrors with retries.  The response is returned
    as a valid GeoJSON ``FeatureCollection`` dict that can be fed directly
    to ``geopandas`` with no post-processing.

    Parameters
    ----------
    left, bottom, right, top : float
        Bounding box edges as longitudes and latitudes in degrees, WGS84
        (EPSG:4326), rounded to 6 decimals (about 0.1 m).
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
        when it is set, otherwise to overpass-api.de and VK Maps
        (maps.mail.ru).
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
    source : {"overpass", "overturemaps"}, optional
        Where the features come from.  Defaults to ``"overpass"``, the Overpass
        API.  ``"overturemaps"`` reads Overture Maps' public GeoParquet release,
        which is built from OSM, with no Overpass query; it needs the
        ``tiny-osm[overturemaps]`` extra and takes only the three presets.
        ``OSMFilters.HIGHWAY`` gives Overture's road segments, with their road
        class as ``highway``; ``OSMFilters.WATER_BODY`` and ``OSMFilters.WATERWAY``
        give Overture's water features whose OSM tags pass the preset, with those
        tags.  ``servers``, ``include_node_ids``, ``date``, and ``cache_dir``
        apply to Overpass only.
    release : str, optional
        The Overture release to read, such as ``"2026-12-16.0"``, for
        ``source="overturemaps"`` only.  Defaults to the latest release.  Overture
        keeps a release public for about 60 days.  The release read is logged at
        ``INFO``.  While Overture's STAC catalog and file index both fail, a
        pinned release is still read, file by file, and an unpinned call raises
        ``OvertureError`` unless an earlier call in the process read the newest
        release's index.  Without the index, a release of 60 days or more raises,
        and after an index answer of 404 or 410 so does one the catalog does not
        list.

    Returns
    -------
    dict[str, Any]
        A GeoJSON FeatureCollection dict, ``{"type": "FeatureCollection",
        "features": [...]}``, where every feature has an ``osm_type`` and
        ``osm_id`` in its ``properties`` alongside the OSM tags.  An Overture
        feature has them only when Overture lists one OSM element as the source
        of the whole feature, and always has ``overture_id``.

    Raises
    ------
    ValidationError
        If the bounding box is invalid, ``servers`` is empty, a server is not an
        http or https URL, ``date`` is malformed, before 2012-09-12 06:55 UTC, or
        in the future, or ``cache_dir`` is empty. With ``source="overturemaps"``,
        also if the filter is not a preset, ``release`` is not a release id, or
        an Overpass-only argument is given. It subclasses ``ValueError``.
    OverpassError
        If all Overpass mirrors fail to return a response.
    OvertureError
        If Overture's release catalog, file index, or data files cannot be read,
        such as a ``release`` that is no longer public.
    ImportError
        If ``source="overturemaps"`` and pyarrow, or shapely 2.1 or newer, is not
        installed.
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
    # float() first: a rounded numpy.float32 still prints as a long float in the query.
    left, bottom, right, top = (round(float(v), 6) for v in (left, bottom, right, top))
    validate_bbox(left, bottom, right, top)
    if source == "overturemaps":
        overture_type, filters = _overture_args(
            osm_filter,
            release,
            servers=servers,
            include_node_ids=include_node_ids,
            date=date,
            cache_dir=cache_dir,
        )
        from tiny_osm import _overture

        return _overture.fetch(
            (left, bottom, right, top),
            overture_type,
            filters,
            include_nodes=include_nodes,
            release=release,
        )
    if source != "overpass":
        msg = f'source must be "overpass" or "overturemaps", got {source!r}'
        raise ValidationError(msg)
    if release is not None:
        msg = 'release applies only to source="overturemaps"'
        raise ValidationError(msg)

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
