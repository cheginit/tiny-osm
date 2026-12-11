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
`shapely`, and `networkx`, a heavy dependency stack, that can be slow to install in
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

```console
pip install tiny-osm
```

Or with conda/pixi:

```console
pixi add tiny-osm
```

> **Tip:** If [`orjson`](https://github.com/ijl/orjson) is installed, `tiny-osm` uses it
> automatically for faster JSON parsing of Overpass API responses.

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

# OSM as it stood on a date, for results that do not change between runs
highways_2020 = tiny_osm.fetch(*bbox, osm_filter=tiny_osm.OSMFilters.HIGHWAY, date="2020-01-01")

# Keep answers on disk so a rerun skips the servers; entries never expire
highways = tiny_osm.fetch(*bbox, osm_filter=tiny_osm.OSMFilters.HIGHWAY, cache_dir="osm-cache")
```

`TINY_OSM_CACHE_DIR` sets the cache directory when `cache_dir` is not given. Pair the
cache with `date` for answers that cannot go stale, or delete the directory to refresh
it.

### Filters

| `osm_filter`            | What it queries                                                             |
| ----------------------- | --------------------------------------------------------------------------- |
| `OSMFilters.HIGHWAY`    | `highway=*` ways (excluding areas, abandoned, planned, raceway)             |
| `OSMFilters.WATERWAY`   | `waterway=*` ways                                                           |
| `OSMFilters.WATER_BODY` | Closed water features: ponds, lakes, reservoirs, detention/retention basins |
| any string              | Raw Overpass QL tag-filter (e.g. `'["amenity"="restaurant"]'`)              |

### What it handles

- Auto-subdivides large bounding boxes into tiles
- Retries across multiple Overpass API mirrors with automatic failover
- Assembles multi-polygon relations (ring stitching, hole assignment)
- Deduplicates elements across tile boundaries
- Applies the OSM polygon-features rule tree (area=yes/no, coastline exceptions, etc.)

### Overpass servers

`fetch` tries overpass-api.de, then overpass.private.coffee. Pick other interpreter URLs
with the `servers` argument or the `TINY_OSM_SERVERS` environment variable
(comma-separated); the argument wins over the variable.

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

## Contributing

Contributions are welcome! See the
[contributing guide](https://github.com/cheginit/tiny-osm/blob/main/AGENTS.md) for
details.

## License

MIT License. See [LICENSE](https://github.com/cheginit/tiny-osm/blob/main/LICENSE) for
details.
