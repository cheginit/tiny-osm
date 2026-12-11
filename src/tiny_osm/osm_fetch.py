"""Fetch OpenStreetMap data for a bounding box as a GeoJSON FeatureCollection.

Large bounding boxes are automatically subdivided into tiles and fetched
sequentially via the Overpass API.  Responses from every tile are merged,
deduplicated by ``(type, id)``, and converted to valid GeoJSON.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from tiny_osm._geojson import elements_to_features
from tiny_osm._query import build_overpass_query, subdivide_bbox, validate_bbox
from tiny_osm._transport import fetch_one_query, resolve_servers
from tiny_osm.exceptions import OverpassError

__all__ = ["OSMFilters", "fetch"]


class OSMFilters:
    """Predefined Overpass QL tag-filter strings for :func:`fetch`.

    Each attribute is a valid ``osm_filter`` value — either a single string
    or a tuple of strings (which :func:`fetch` issues as separate queries
    and merges into one FeatureCollection).  Any other Overpass QL tag-filter
    string works too.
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
        (e.g. ``'["amenity"="restaurant"]'``).  When a sequence is given,
        each filter is queried separately and the results are merged into a
        single deduplicated FeatureCollection.
    servers : sequence of str, optional
        Overpass interpreter URLs to try, in order.  Defaults to the
        comma-separated URLs in the ``TINY_OSM_SERVERS`` environment variable
        when it is set, otherwise to overpass-api.de and
        overpass.private.coffee.
    include_nodes : bool, optional
        Also fetch tagged nodes that match the filter, as ``Point`` features.
        Defaults to ``False``: ways and relations only, so the presets return no
        crossings, signals, or dams.  Point-mapped features such as shops and
        restaurants need ``True``.

    Returns
    -------
    dict[str, Any]
        A GeoJSON FeatureCollection dict — ``{"type": "FeatureCollection",
        "features": [...]}`` — where every feature has an ``osm_type`` and
        ``osm_id`` in its ``properties`` alongside the OSM tags.

    Raises
    ------
    ValidationError
        If the bounding box is invalid, ``servers`` is empty, or a server is not an
        http or https URL. It subclasses ``ValueError``.
    OverpassError
        If all Overpass mirrors fail to return a response.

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

    filters = [osm_filter] if isinstance(osm_filter, str) else list(osm_filter)
    tiles = subdivide_bbox(left, bottom, right, top)
    queries = [
        build_overpass_query(*tile, f, include_nodes=include_nodes)
        for tile in tiles
        for f in filters
    ]

    try:
        responses = [fetch_one_query(q, servers) for q in queries]
    except Exception as exc:
        raise OverpassError from exc

    return elements_to_features(responses)
