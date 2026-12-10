"""Fetch OpenStreetMap data for a bounding box as a GeoJSON FeatureCollection.

Large bounding boxes are automatically subdivided into tiles and fetched
sequentially via the Overpass API.  Responses from every tile are merged,
deduplicated by ``(type, id)``, and converted to valid GeoJSON.
"""

from __future__ import annotations

import atexit
import contextlib
import math
import os
import re
import time
from collections.abc import Sequence
from typing import Any

import httpx2

try:
    from orjson import loads as _json_loads  # pyright: ignore[reportMissingImports]
except ImportError:
    from json import loads as _json_loads

from tiny_osm._geojson import elements_to_features
from tiny_osm._logging import logger
from tiny_osm.exceptions import OverpassError

__all__ = ["OSMFilters", "fetch"]


_SERVERS_ENV = "TINY_OSM_SERVERS"  # comma-separated interpreter URLs
_OVERPASS_MIRRORS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",  # no rate limits
]
_OVERPASS_SERVER_TIMEOUT = 180  # seconds the server spends executing the query
_OVERPASS_TRANSFER_BUFFER = 30  # seconds to receive the response body
_CLIENT_TIMEOUT = _OVERPASS_SERVER_TIMEOUT + _OVERPASS_TRANSFER_BUFFER
_REQUEST_ROUNDS = 3  # max rounds - each round tries every mirror once
_TRANSPORT_BACKOFF = 1.0  # base seconds for transport-error backoff within a round
_BUSY_BACKOFF = 55.0  # seconds to wait between rounds
_RATE_LIMIT_COOLDOWN = 30.0  # Overpass operators ban IPs that query again sooner after a 429
_USER_AGENT = "tiny-osm (https://github.com/cheginit/tiny-osm)"
_HTTP_HEADERS = {
    "User-Agent": _USER_AGENT,
    "referer": _USER_AGENT,
    "Accept-Language": "en",
}
_STATUS_POLL_PAUSE = 5  # seconds between /status re-polls when no slot is free
_STATUS_POLL_MAX = 12  # maximum number of /status polls before giving up

_MAX_QUERY_AREA_M2 = 50_000 * 50_000  # 2 500 km²

# Module-level HTTP clients — one per mirror so TCP/TLS connections are
# reused across ``fetch`` calls for the lifetime of the process.
_TIMEOUT = httpx2.Timeout(_CLIENT_TIMEOUT)
_CLIENTS: dict[str, httpx2.Client] = {}
_COOLDOWN_UNTIL: dict[str, float] = {}  # mirror -> time.monotonic() when it may be queried


def _client(mirror: str) -> httpx2.Client:
    """Return the pooled client for *mirror*, creating it on first use."""
    if mirror not in _CLIENTS:
        _CLIENTS[mirror] = httpx2.Client(timeout=_TIMEOUT, headers=_HTTP_HEADERS)
    return _CLIENTS[mirror]


def _resolve_servers(servers: Sequence[str] | None) -> list[str]:
    """Return *servers*, else ``TINY_OSM_SERVERS``, else the default mirrors."""
    if servers is None:
        env = os.environ.get(_SERVERS_ENV, "")
        servers = env.split(",") if env.strip() else _OVERPASS_MIRRORS
    resolved = [s.strip() for s in ([servers] if isinstance(servers, str) else servers)]
    resolved = [s for s in resolved if s]
    if not resolved:
        msg = "servers must contain at least one Overpass interpreter URL"
        raise ValueError(msg)
    return resolved


def _close_clients() -> None:
    """Close all module-level HTTP clients on process exit."""
    for c in _CLIENTS.values():
        c.close()


atexit.register(_close_clients)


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


def _bbox_area_m2(left: float, bottom: float, right: float, top: float) -> float:
    """Approximate bounding box area via an equirectangular projection."""
    lat_m = (top - bottom) * 111_320.0
    lon_m = (right - left) * 111_320.0 * math.cos(math.radians((bottom + top) / 2))
    return abs(lat_m * lon_m)


def _subdivide_bbox(
    left: float, bottom: float, right: float, top: float
) -> list[tuple[float, float, float, float]]:
    """Split bbox into an nxn grid if it exceeds _MAX_QUERY_AREA_M2."""
    area = _bbox_area_m2(left, bottom, right, top)
    if area <= _MAX_QUERY_AREA_M2:
        return [(left, bottom, right, top)]
    n = math.ceil(math.sqrt(area / _MAX_QUERY_AREA_M2))
    lon_step = (right - left) / n
    lat_step = (top - bottom) / n
    return [
        (
            left + i * lon_step,
            bottom + j * lat_step,
            left + (i + 1) * lon_step,
            bottom + (j + 1) * lat_step,
        )
        for i in range(n)
        for j in range(n)
    ]


def _validate_bbox(left: float, bottom: float, right: float, top: float) -> None:
    """Validate that the bbox is a well-formed WGS84 bounding box."""
    if left >= right:
        msg = f"left ({left}) must be less than right ({right})"
        raise ValueError(msg)
    if bottom >= top:
        msg = f"bottom ({bottom}) must be less than top ({top})"
        raise ValueError(msg)


def _build_overpass_query(
    left: float,
    bottom: float,
    right: float,
    top: float,
    osm_filter: str,
) -> str:
    bbox_str = f"{bottom},{left},{top},{right}"
    settings = f"[out:json][timeout:{_OVERPASS_SERVER_TIMEOUT}]"
    # Query both ways and relations so that polygon features (e.g.
    # multipolygon water bodies) are captured alongside linear ones.
    # `out geom;` embeds coordinates inline — no node-recursion needed.
    return f"{settings};(way{osm_filter}({bbox_str});relation{osm_filter}({bbox_str}););out geom;"


def _parse_status(text: str) -> tuple[str, float]:
    """Parse a /status response body into a (action, seconds) decision.

    Returns one of:

    - ``("done", 0)`` - a slot is free, the mirror has no slot management, or
      the format is unrecognized; proceed with the query immediately.
    - ``("poll", 0)`` - all slots are currently occupied; sleep briefly and
      re-poll ``/status``.
    - ``("wait", N)`` - a slot becomes free in ``N`` seconds; sleep then proceed.
    """
    lines = text.strip().splitlines()

    # Rate limit: 0 means the mirror has no slot management (e.g. private.coffee).
    rate_limit = 0
    for line in lines:
        if line.startswith("Rate limit:"):
            with contextlib.suppress(IndexError, ValueError):
                rate_limit = int(line.split(":")[1].strip())
            break
    if rate_limit == 0:
        return ("done", 0.0)

    # Line index 4 holds the slot-availability status when rate_limit > 0.
    try:
        slot_line = lines[4]
        first = slot_line.split()[0]
    except IndexError:
        return ("done", 0.0)

    # Format A: "N slots available now."
    try:
        available = int(first)
    except ValueError:
        available = None
    if available is not None:
        return ("done", 0.0) if available > 0 else ("poll", 0.0)

    # Format B: Slot available after an ISO timestamp, in N seconds.
    if first == "Slot":
        try:
            tokens = slot_line.split()
            wait = max(float(tokens[tokens.index("in") + 1]), 1.0)
        except (ValueError, IndexError):
            return ("poll", 0.0)
        else:
            return ("wait", wait)

    # Format C: "Currently running queries:", all slots occupied.
    # Anything else is an unrecognized status, proceed with the query.
    return ("poll", 0.0) if first == "Currently" else ("done", 0.0)


def _cool_down_on_429(mirror: str, exc: httpx2.HTTPError) -> None:
    """Hold *mirror* back for ``_RATE_LIMIT_COOLDOWN`` seconds if *exc* is a 429."""
    if isinstance(exc, httpx2.HTTPStatusError) and exc.response.status_code == 429:
        _COOLDOWN_UNTIL[mirror] = time.monotonic() + _RATE_LIMIT_COOLDOWN


def _overpass_pause(mirror: str) -> None:
    """Block until an Overpass slot is available on *mirror*.

    Fetches ``{mirror_base}/status`` and parses the slot-availability line.
    Servers with ``Rate limit: 0`` (e.g. overpass.private.coffee) are treated
    as always-available and return immediately.  If the status endpoint is
    unreachable the function returns immediately so the query is attempted
    regardless.
    """
    status_url = mirror.replace("/interpreter", "/status")

    for _ in range(_STATUS_POLL_MAX):
        try:
            resp = _client(mirror).get(status_url, timeout=10)
            resp.raise_for_status()
        except httpx2.HTTPError as exc:
            _cool_down_on_429(mirror, exc)
            return  # unreachable - proceed anyway

        action, seconds = _parse_status(resp.text)
        if action == "done":
            return
        if action == "wait":
            logger.info(f"No Overpass slot on {mirror!r}; waiting {seconds:.0f}s…")
            time.sleep(seconds)
            return
        # action == "poll": all slots occupied, re-check after a short pause.
        time.sleep(_STATUS_POLL_PAUSE)


def _is_retryable(exc: Exception) -> bool:
    """Return True for transient errors worth retrying."""
    if isinstance(exc, httpx2.HTTPStatusError):
        status = exc.response.status_code
        # 429: rate-limited - our slot is occupied by a still-running timed-out query;
        # _overpass_pause on the next attempt will poll /status and wait for a free slot.
        return status == 429 or status >= 500
    return isinstance(exc, httpx2.TransportError)


def _overpass_error_line(text: str) -> str:
    """Return the ``Error: ...`` line of an Overpass HTML error page, tags stripped."""
    for line in text.splitlines():
        if "Error" in line:
            return re.sub(r"<[^>]+>", "", line).strip()
    return text[:200].strip()


def _fetch_one_query(query: str, servers: Sequence[str]) -> dict[str, Any]:  # noqa: C901
    """Send one query, rotating across mirrors and retrying on transient errors.

    Each "round" tries every mirror in *servers* once.  On a
    transient error (429/503/504, a transport error, or a 200 response that is
    not JSON, which a mirror sends when its database is down) the next mirror is
    tried *immediately* - because the primary mirror's 504 often comes back
    within seconds, falling over to the alternate mirror is much faster than
    sleeping 55 s and retrying the same mirror.  Only if *all* mirrors fail
    in a round do we sleep ``_BUSY_BACKOFF`` before the next round, giving
    the servers time to recover.
    """
    last_exc: Exception | None = None
    for round_idx in range(_REQUEST_ROUNDS):
        # Mirrors cooling down after a 429 go last, soonest-available first.
        for mirror in sorted(servers, key=lambda m: _COOLDOWN_UNTIL.get(m, 0.0)):
            # On retry rounds, check /status first: by now the rate-limit
            # window has likely reset and /status reflects real availability.
            # On the first round we skip the check - /status only tracks
            # rate-limit slots, not general server load, so it can say
            # "proceed" while the server is still too busy to respond (504).
            if round_idx > 0:
                _overpass_pause(mirror)
            wait = _COOLDOWN_UNTIL.get(mirror, 0.0) - time.monotonic()
            if wait > 0:
                logger.info(f"{mirror!r} answered 429; waiting {wait:.0f}s before querying it…")
                time.sleep(wait)
            try:
                resp = _client(mirror).post(mirror, data={"data": query})
                resp.raise_for_status()
            except httpx2.HTTPStatusError as exc:
                last_exc = exc
                if not _is_retryable(exc):
                    raise
                _cool_down_on_429(mirror, exc)
                logger.info(f"HTTP {exc.response.status_code} on {mirror!r}; trying next mirror…")
            except httpx2.TransportError as exc:
                last_exc = exc
                logger.debug(f"Transport error on {mirror!r}: {exc}; trying next mirror…")
                time.sleep(_TRANSPORT_BACKOFF)
            else:
                try:
                    return _json_loads(resp.content)
                except ValueError as exc:  # JSONDecodeError from json and orjson
                    last_exc = exc
                    detail = _overpass_error_line(resp.text)
                    logger.warning(
                        f"Non-JSON response from {mirror!r}: {detail}; trying next mirror…"
                    )
        # All mirrors failed this round - sleep before the next round.
        if round_idx < _REQUEST_ROUNDS - 1:
            logger.info(
                f"All mirrors failed round {round_idx + 1}; "
                f"waiting {_BUSY_BACKOFF:.0f}s before next round…"
            )
            time.sleep(_BUSY_BACKOFF)
    assert last_exc is not None  # noqa: S101 - loop always sets it on failure
    raise last_exc


def fetch(
    left: float,
    bottom: float,
    right: float,
    top: float,
    osm_filter: str | Sequence[str],
    *,
    servers: Sequence[str] | None = None,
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

    Returns
    -------
    dict[str, Any]
        A GeoJSON FeatureCollection dict — ``{"type": "FeatureCollection",
        "features": [...]}`` — where every feature has an ``osm_type`` and
        ``osm_id`` in its ``properties`` alongside the OSM tags.

    Raises
    ------
    ValueError
        If the bounding box is invalid or ``servers`` is empty.
    OverpassError
        If all Overpass mirrors fail to return a response.

    Examples
    --------
    Fetch highway features using a preset:

    >>> import geopandas as gpd
    >>> fc = fetch(-97.75, 30.25, -97.70, 30.30, osm_filter=OSMFilters.HIGHWAY)
    >>> gdf = gpd.GeoDataFrame.from_features(fc, crs=4326)

    Fetch with a custom Overpass filter:

    >>> fc = fetch(-97.75, 30.25, -97.70, 30.30, osm_filter='["amenity"="restaurant"]')
    """
    _validate_bbox(left, bottom, right, top)
    servers = _resolve_servers(servers)

    filters = [osm_filter] if isinstance(osm_filter, str) else list(osm_filter)
    tiles = _subdivide_bbox(left, bottom, right, top)
    queries = [_build_overpass_query(*tile, f) for tile in tiles for f in filters]

    try:
        responses = [_fetch_one_query(q, servers) for q in queries]
    except Exception as exc:
        raise OverpassError from exc

    return elements_to_features(responses)
