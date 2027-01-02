# TinyOSM: Lightweight OpenStreetMap GeoJSON Fetcher

[![PyPI](https://img.shields.io/pypi/v/tiny-osm)](https://pypi.org/project/tiny-osm/)
[![Conda](https://img.shields.io/conda/vn/conda-forge/tiny-osm)](https://anaconda.org/conda-forge/tiny-osm)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Binder](https://mybinder.org/badge_logo.svg)](https://mybinder.org/v2/gh/cheginit/tiny-osm/HEAD?labpath=docs%2Fexamples)

[![codecov](https://codecov.io/gh/cheginit/tiny-osm/graph/badge.svg?token=U2638J9WKM)](https://codecov.io/gh/cheginit/tiny-osm)
[![CI](https://github.com/cheginit/tiny-osm/actions/workflows/ci.yml/badge.svg)](https://github.com/cheginit/tiny-osm/actions/workflows/ci.yml)
[![Documentation](https://github.com/cheginit/tiny-osm/actions/workflows/docs.yml/badge.svg)](https://github.com/cheginit/tiny-osm/actions/workflows/docs.yml)
[![Downloads](https://static.pepy.tech/badge/tiny-osm)](https://pepy.tech/project/tiny-osm)

Fetch OpenStreetMap data for a bounding box as GeoJSON. One function, one dependency,
minimal footprint.

## Why

[OSMnx](https://github.com/gboeing/osmnx) is the go-to tool for working with
OpenStreetMap data in Python. It handles street-network analysis, building footprints,
amenity lookups, graph-theoretic routing, and more. But it pulls in `geopandas`,
`shapely`, and `networkx`, a heavy dependency stack that can be slow to install in
constrained environments like AWS Lambda, minimal Docker images, or CI runners.

`tiny-osm` exists for the narrower case where you just need **OSM features as clean
GeoJSON**. It ships with presets for roads, waterways, and water bodies, and accepts any
Overpass QL tag-filter for custom queries. It has one runtime dependency (`httpx2`),
installs in seconds, and returns standards-compliant GeoJSON that works with any
downstream tool such as `geopandas`, `shapely`, or even a JavaScript map library.

|               | `tiny-osm`              | `osmnx`                                      |
| ------------- | ----------------------- | -------------------------------------------- |
| Dependencies  | 1 (`httpx2`)            | 7+ (`geopandas`, `shapely`, `networkx`, ...) |
| Output format | GeoJSON dicts           | GeoDataFrames/`networkx` graphs              |
| Scope         | Any Overpass tag-filter | Full OSM toolkit                             |
| API surface   | 1 function              | Dozens of modules                            |

## Installation

`tiny-osm` needs Python 3.12 or later.

```console
pip install tiny-osm
```

Or with conda/pixi:

```console
pixi add tiny-osm
```

> **Tip:** If [`msgspec`](https://github.com/jcrist/msgspec) is installed, `tiny-osm`
> uses it to decode Overpass answers, about twice as fast as the standard library. On a
> 250 MB answer that saves about 0.8 s, so it matters only for large areas.

## Usage

```python
import tiny_osm

# Each call returns a GeoJSON FeatureCollection dict
bbox = (-97.75, 30.25, -97.70, 30.30)
highways = tiny_osm.fetch(*bbox, osm_filter=tiny_osm.OSMFilters.HIGHWAY)
waterways = tiny_osm.fetch(*bbox, osm_filter=tiny_osm.OSMFilters.WATERWAY)
water_bodies = tiny_osm.fetch(*bbox, osm_filter=tiny_osm.OSMFilters.WATER_BODY)

# Load into geopandas (optional - tiny-osm doesn't require it)
import geopandas as gpd

gdf = gpd.GeoDataFrame.from_features(highways, crs=4326)

# Custom Overpass QL filter
parks = tiny_osm.fetch(*bbox, osm_filter='["leisure"="park"]')

# Point-mapped features need include_nodes=True; tagged nodes become Points
restaurants = tiny_osm.fetch(*bbox, osm_filter='["amenity"="restaurant"]', include_nodes=True)

# Node ids per way (properties["osm_nodes"]), to join a network at shared nodes
highways = tiny_osm.fetch(*bbox, osm_filter=tiny_osm.OSMFilters.HIGHWAY, include_node_ids=True)

# OSM as it stood on a date, for results that do not change between runs
highways_2020 = tiny_osm.fetch(*bbox, osm_filter=tiny_osm.OSMFilters.HIGHWAY, date="2020-01-01")

# Keep answers on disk so a rerun skips the servers; entries never expire
highways = tiny_osm.fetch(*bbox, osm_filter=tiny_osm.OSMFilters.HIGHWAY, cache_dir="osm-cache")
```

`TINY_OSM_CACHE_DIR` sets the cache directory when `cache_dir` is not given. An entry
answers the same query to the same servers, in any order, so a different `servers` list
fetches again. Pair the cache with `date` for answers that cannot go stale, or delete
the directory to refresh it.

### Filters

| `osm_filter`            | What it queries                                                    |
| ----------------------- | ------------------------------------------------------------------ |
| `OSMFilters.HIGHWAY`    | `highway=*` ways (excluding areas, abandoned, planned, raceway)    |
| `OSMFilters.WATERWAY`   | `waterway=*` ways                                                  |
| `OSMFilters.WATER_BODY` | Water bodies: ponds, lakes, reservoirs, detention/retention basins |
| any string              | Raw Overpass QL tag-filter (e.g. `'["amenity"="restaurant"]'`)     |

Each filter queries ways and relations. Only `type=multipolygon` and `type=boundary`
relations become features; routes, waterway relations, and other types are dropped, so a
filter that matches only such relations returns an empty collection. Pass
`include_nodes=True` to also get tagged nodes, which is how most shops, restaurants, and
other points of interest are mapped.

### What it handles

- Rounds the bounding box, in degrees of longitude and latitude, to 6 decimals (about
    0.1 m).
- Splits a bounding box over 2,500 km² into tiles and deduplicates the elements that
    come back from more than one tile.
- Tries the next Overpass mirror when one is busy or down, refuses the query, or answers
    with an error page or a JSON error. After a 429 it leaves that mirror alone for 30
    s, and after three failed rounds it raises `tiny_osm.OverpassError`, whose message
    ends with the last failure. A query a mirror rejects as malformed (HTTP 400) raises
    at once.
- Assembles multipolygon and boundary relations: stitches rings from their member ways,
    in an order fixed by the geometry and without edges that lie on no ring, such as a
    spur, and fills them by the even-odd rule, so shared edges cancel, holes that share
    edges merge, a hole that touches its shell at points splits it, and an outer ring
    inside another becomes a hole. Inner rings that a cycle of their edges joins are
    dropped together when one of their vertices lies outside the outer rings. Every
    geometric test is exact integer arithmetic on OSM's 1e-7 degree grid, and edges that
    cross, which only invalid data has, are snap rounded to that grid, so the output
    stays valid.
- Winds rings as RFC 7946 asks (shells counterclockwise, holes clockwise) and applies
    the OSM polygon-features rules (area=yes/no, coastline exceptions, etc.) to closed
    ways.
- Raises `tiny_osm.ValidationError`, a `ValueError`, for a bad bounding box, server
    list, or date before sending any request.

### Overpass servers

`fetch` tries overpass-api.de, then VK Maps (maps.mail.ru). A query with `date` timed
out on VK Maps when tried (2026-12-14), so a dated query that reaches it fails over.
Pick other interpreter URLs with the `servers` argument or the `TINY_OSM_SERVERS`
environment variable (comma-separated); the argument wins over the variable.

```python
fc = tiny_osm.fetch(
    *bbox,
    osm_filter=tiny_osm.OSMFilters.HIGHWAY,
    servers=["https://maps.mail.ru/osm/tools/overpass/api/interpreter"],
)
```

```bash
export TINY_OSM_SERVERS="https://maps.mail.ru/osm/tools/overpass/api/interpreter,https://overpass-api.de/api/interpreter"
```

### Overture Maps

`source="overturemaps"` reads the three presets from the public GeoParquet release of
[Overture Maps](https://overturemaps.org), which is built from OSM, and sends no
Overpass query. Over a 3 by 3 km box each layer took 2 to 3 s (2026-12-17), against 32
to 39 s per Overpass query. It needs the `overturemaps` extra, which adds `pyarrow` and
`shapely`:

```console
pip install "tiny-osm[overturemaps]"
```

The conda-forge package has no extras, so add the two packages yourself:

```console
pixi add tiny-osm pyarrow "shapely>=2.1"
```

```python
roads = tiny_osm.fetch(*bbox, osm_filter=tiny_osm.OSMFilters.HIGHWAY, source="overturemaps")

# Pin a release; the default is the latest
ponds = tiny_osm.fetch(
    *bbox,
    osm_filter=tiny_osm.OSMFilters.WATER_BODY,
    source="overturemaps",
    release="2026-12-16.0",
)
```

| `osm_filter`            | What it reads                                                          |
| ----------------------- | ---------------------------------------------------------------------- |
| `OSMFilters.HIGHWAY`    | Road segments; the road class, in OSM's `highway` values, as `highway` |
| `OSMFilters.WATER_BODY` | Water features whose OSM tags pass the preset's rules, with the tags   |
| `OSMFilters.WATERWAY`   | Water features with a `waterway` tag, with their OSM tags              |

- Overture keeps a release public for about 60 days. After that a pinned release raises
    `tiny_osm.OvertureError`. `tiny_osm.configure_logger(level="INFO")` shows which
    release each call read.
- Overture's STAC host answered HTTP 429 for over a minute on 2026-12-17, and its file
    indexes answered 410 on 2027-01-02 for releases still in the bucket. When its
    catalog fails, `fetch` takes the newest release folder in Overture's S3 bucket and
    reads it through the release's file index. When the file index fails for a release
    the catalog or `release` named, `fetch` reads every file of the layer, about 10 s
    for roads. Overture may be deleting a release of 60 days or more, so such a release
    raises `tiny_osm.OvertureError` when its index fails. After an index answer of 404
    or 410 the catalog must also list the release. When the catalog and the index both
    fail for a call without `release`, it raises `tiny_osm.OvertureError`, since an
    unannounced folder may still be uploading. A process reads each release's index
    once, so a later call for that release survives an index outage. A call that pins
    `release` needs the catalog only after an index answer of 404 or 410.
- Overture splits and joins OSM ways at road connectors. A feature has `osm_type` and
    `osm_id` only when Overture lists one OSM element as the source of the whole
    feature, so a segment built from several ways has neither; every feature has
    `overture_id`.
- Road segments have no `lanes`, and Overture's class `unknown` is not an OSM `highway`
    value.
- On the three US boxes checked (2026-12-17), Overture's water features held nothing
    tagged only `landuse=basin` or `basin=*`, so `WATER_BODY` missed detention basins
    mapped that way.
- Any other filter, or `servers`, `include_node_ids`, `date`, or `cache_dir`, raises
    `tiny_osm.ValidationError`. `include_nodes=True` adds the Point features.

### Logging

`tiny-osm` logs to its own `tiny_osm` logger, which does not reach the root logger. The
console shows warnings by default; `configure_logger` shows more, such as each mirror
switch, or writes to a file.

```python
tiny_osm.configure_logger(verbose=True)  # DEBUG and up on the console
tiny_osm.configure_logger(file="tiny_osm.log")  # also write to a file
```

## Contributing

Contributions are welcome! See the
[contributing guide](https://github.com/cheginit/tiny-osm/blob/main/AGENTS.md) for
details.

## License

MIT License. See [LICENSE](https://github.com/cheginit/tiny-osm/blob/main/LICENSE) for
details.
