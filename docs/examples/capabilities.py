# ---
# jupyter:
#   jupytext:
#     cell_metadata_filter: -all
#     formats: ipynb,py:percent
#     notebook_metadata_filter: kernelspec,jupytext
#     text_representation:
#       extension: .py
#       format_name: percent
#       format_version: '1.3'
#       jupytext_version: 1.19.8
#   kernelspec:
#     display_name: dev
#     language: python
#     name: python3
# ---

# %% [markdown]
# # Points, snapshots, and the cache
#
# `fetch` takes a few keyword arguments beyond the bounding box and the filter. This
# notebook shows each one in Austin, TX: tagged nodes as points, OSM as it stood on a
# past date, an answer cache on disk, and the mirrors to ask. It ends with the geometry
# checks that every answer passes and the errors a bad argument raises.
#
# Most queries here pass `cache_dir="cache"`, so a rerun of the notebook reads their
# answers from disk. With `TINY_OSM_CACHE_DIR` unset, two go to a server on every run:
# the undated "today" snapshot, whose cached answer would keep the first run's day, and
# the cache section's first call, which uses an empty directory on purpose.

# %%
from __future__ import annotations

import functools
import tempfile
import time
from pathlib import Path

import geopandas as gpd
import matplotlib.pyplot as plt
import shapely

import tiny_osm
from tiny_osm import OSMFilters

# Tried in order: the next mirror answers when one is busy, down, or refuses the query.
SERVERS = [
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
    "https://overpass-api.de/api/interpreter",
]
fetch = functools.partial(tiny_osm.fetch, servers=SERVERS, cache_dir="cache")

# %% [markdown]
# ## Points
#
# By default `fetch` asks for ways and relations, so the presets return lines and areas
# only. Shops, restaurants, and other points of interest are mostly mapped as nodes;
# `include_nodes=True` adds them as `Point` features.

# %%
DOWNTOWN = (-97.75, 30.26, -97.735, 30.275)
RESTAURANTS = '["amenity"="restaurant"]'
without = fetch(*DOWNTOWN, RESTAURANTS)
with_nodes = fetch(*DOWNTOWN, RESTAURANTS, include_nodes=True)

for name, fc in [("ways and relations", without), ("with nodes", with_nodes)]:
    types = gpd.GeoDataFrame.from_features(fc, crs=4326).geom_type.value_counts()
    print(f"{name}: {types.to_dict()}")

# %% [markdown]
# ## A snapshot date
#
# OSM changes every day, so the same call returns different features from one month to
# the next. `date=` returns OSM as it stood at that time, so a model built from it can be
# built again later from the same data. It takes an ISO 8601 string, a `date`, or a
# `datetime`; a time without a zone is UTC. In Mueller, a neighborhood on Austin's old
# airport, OSM held almost no buildings at the start of 2014.

# %%
MUELLER = (-97.707, 30.292, -97.694, 30.306)
answers = {
    "2014-01-01": fetch(*MUELLER, '["building"]', date="2014-01-01"),
    # Undated, so left out of the cache: a cached answer would keep the first run's day.
    "today": tiny_osm.fetch(*MUELLER, '["building"]', servers=SERVERS),
}
snapshots = {label: gpd.GeoDataFrame.from_features(fc, crs=4326) for label, fc in answers.items()}
for label, gdf in snapshots.items():
    print(f"{label}: {len(gdf)} buildings")

# %%
fig, axes = plt.subplots(1, 2, figsize=(10, 5.5), sharex=True, sharey=True)
for ax, (label, gdf) in zip(axes, snapshots.items(), strict=True):
    gdf.plot(ax=ax, color="#c0504d", linewidth=0)
    ax.set_title(f"Buildings in Mueller, {label}")
    ax.set_axis_off()
fig.tight_layout()
fig.savefig("images/capabilities.png", dpi=110, bbox_inches="tight")
plt.show()

# %% [markdown]
# ## The answer cache
#
# With `cache_dir`, or the `TINY_OSM_CACHE_DIR` environment variable, each query's
# complete answer is kept as one JSON file named by a hash of the query and the servers
# asked. The same query to the same servers reads that file and sends no request. Entries never expire, so pair the cache
# with `date` for answers that cannot go stale, or delete the directory to refresh it.
# This section uses a new, empty directory, so its first call always goes to a server.

# %%
fresh = tempfile.mkdtemp()
for attempt in ("first", "second"):
    start = time.perf_counter()
    tiny_osm.fetch(*DOWNTOWN, OSMFilters.HIGHWAY, servers=SERVERS, cache_dir=fresh)
    print(f"{attempt} call: {time.perf_counter() - start:.2f} s")
print("files in the cache:", [p.suffix for p in Path(fresh).iterdir()])

# %% [markdown]
# ## Geometry you can use as is
#
# Closed water bodies come back as polygons, with holes for islands; a basin outline
# mapped as an open way stays a line. For a multipolygon
# relation, rings are stitched from its member ways and each hole sits in the innermost
# shell around it. Every ring is wound the way RFC 7946 asks: shells counterclockwise,
# holes clockwise. Shapely agrees.

# %%
LAKE_AUSTIN = (-97.82, 30.28, -97.76, 30.33)
water = gpd.GeoDataFrame.from_features(fetch(*LAKE_AUSTIN, OSMFilters.WATER_BODY), crs=4326)
# The preset also matches open ways (a basin outline drawn as a line); only areas have rings.
polygons = water[water.geom_type.isin(["Polygon", "MultiPolygon"])].geometry.explode(
    index_parts=False
)
print(water.geom_type.value_counts().to_dict())
print("all valid:", bool(water.is_valid.all()))
print("shells counterclockwise:", bool(shapely.is_ccw(polygons.exterior).all()))
holes = [ring for polygon in polygons for ring in polygon.interiors]
print(f"{len(holes)} holes, all clockwise:", not any(shapely.is_ccw(holes)))

# %% [markdown]
# ## Argument checks
#
# A bad argument raises `tiny_osm.ValidationError`, a `ValueError`, before any request:
# a bounding box with its corners swapped or outside WGS84, an empty or malformed server
# list, or a date Overpass holds no history for. Server failures raise
# `tiny_osm.OverpassError` instead.

# %%
bad_calls = {
    "swapped corners": lambda: tiny_osm.fetch(-97.70, 30.25, -97.75, 30.30, "[x]"),
    "before Overpass history": lambda: tiny_osm.fetch(*DOWNTOWN, "[x]", date="2010-01-01"),
    "not a URL": lambda: tiny_osm.fetch(*DOWNTOWN, "[x]", servers=["overpass-api.de"]),
}
for name, call in bad_calls.items():
    try:
        call()
    except tiny_osm.ValidationError as exc:
        print(f"{name}: {exc}")
