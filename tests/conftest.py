"""Session-scoped fixtures for network tests.

Overpass API public mirrors enforce a per-IP rate limit.  All network tests
share pre-fetched results to keep the total number of API calls to a minimum,
and a brief sleep is inserted between consecutive requests so that consecutive
test runs don't trigger 429 / 504 responses.
"""

from __future__ import annotations

import time
from typing import Any

import pytest

import tiny_osm

# ---------------------------------------------------------------------------
# Bounding boxes
# ---------------------------------------------------------------------------
# ~300 m x 300 m box in dense urban Austin (streets guaranteed).
_STREETS_BBOX = (-97.742, 30.264, -97.739, 30.267)

# ~300 m x 300 m box straddling the Colorado River in Austin.
_RIVERS_BBOX = (-97.742, 30.259, -97.739, 30.262)

_OVERPASS_COOLDOWN = 10  # seconds to wait between consecutive requests


def _fetch_or_skip(*args: object, **kwargs: object) -> dict[str, Any]:
    """Call tiny_osm.fetch and skip the test session if all mirrors are unavailable."""
    try:
        return tiny_osm.fetch(*args, **kwargs)  # type: ignore[arg-type]
    except tiny_osm.OverpassError as exc:
        # A 4xx other than a refusal or 429 is a bug in tiny-osm, not an outage.
        status = getattr(getattr(exc.__cause__, "response", None), "status_code", None)
        if status is not None and 400 <= status < 500 and status not in (403, 406, 429):
            raise
        pytest.skip(f"Overpass API unavailable: {exc}")


@pytest.fixture(scope="session")
def osm_streets_result() -> dict[str, Any]:
    """Fetch streets layer once for the whole test session."""
    return _fetch_or_skip(*_STREETS_BBOX, osm_filter=tiny_osm.OSMFilters.HIGHWAY)


@pytest.fixture(scope="session")
def osm_rivers_result(osm_streets_result: dict[str, Any]) -> dict[str, Any]:
    """Fetch waterways layer once, with a cooldown after the highway request."""
    time.sleep(_OVERPASS_COOLDOWN)
    return _fetch_or_skip(*_RIVERS_BBOX, osm_filter=tiny_osm.OSMFilters.WATERWAY)
