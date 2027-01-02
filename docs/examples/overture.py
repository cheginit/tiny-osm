# ---
# jupyter:
#   jupytext:
#     cell_metadata_filter: -all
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
# # Overture Maps as the source
#
# The public Overpass servers allow few queries per IP, and each query waits for a slot.
# `source="overturemaps"` reads the three presets from the public GeoParquet release of
# [Overture Maps](https://overturemaps.org), which Overture builds from OSM, so no
# Overpass server sees the request. It needs the `overturemaps` extra:
#
# ```console
# pip install "tiny-osm[overturemaps]"
# ```
#
# This notebook reads streets, waterways, and water bodies over the downtown Austin, TX
# box of the [Austin example](austin_tx.md), then looks at what the features carry and
# how a release is chosen.

# %%
from __future__ import annotations

import time

import geopandas as gpd
import matplotlib.patches as mpatches
import matplotlib.pyplot as plt

import tiny_osm
from tiny_osm import OSMFilters

# Log the Overture release each call reads.
tiny_osm.configure_logger(level="INFO")

# %% [markdown]
# ## 1 · Fetch the three presets
#
# The call is the Overpass one plus `source="overturemaps"`, and the result is the same
# GeoJSON `FeatureCollection` dict.

# %%
BBOX = (-97.775, 30.245, -97.725, 30.295)
PRESETS = {
    "streets": OSMFilters.HIGHWAY,
    "waterways": OSMFilters.WATERWAY,
    "water_bodies": OSMFilters.WATER_BODY,
}

layers = {}
for name, osm_filter in PRESETS.items():
    start = time.perf_counter()
    fc = tiny_osm.fetch(*BBOX, osm_filter=osm_filter, source="overturemaps")
    seconds = time.perf_counter() - start
    print(f"{name}: {len(fc['features'])} features in {seconds:.1f} s", flush=True)
    layers[name] = gpd.GeoDataFrame.from_features(fc, crs=4326)

streets, waterways, water_bodies = layers["streets"], layers["waterways"], layers["water_bodies"]

# %% [markdown]
# ## 2 · What a feature carries
#
# A road segment carries Overture's road class as `highway`, which uses OSM's `highway`
# values plus `unknown`. Segments have no `lanes`.

# %%
streets["highway"].value_counts()

# %% [markdown]
# Overture splits OSM ways where roads connect and joins consecutive ways into one
# segment. A segment built from several ways names no single OSM element, so it has no
# `osm_type` or `osm_id`. Every feature has `overture_id`, Overture's own id.

# %%
streets["osm_id"] = streets["osm_id"].astype("Int64")
several = streets["osm_id"].isna()
print(f"{several.sum()} of {len(streets)} segments have no single OSM way as their source")
streets[["highway", "osm_type", "osm_id", "overture_id"]].head()

# %% [markdown]
# A water feature carries its OSM tags, and `WATER_BODY` and `WATERWAY` keep the
# features whose tags pass the same rules as the Overpass filters. On the US boxes
# checked, Overture held no water feature tagged only `landuse=basin` or `basin=*`, so
# detention basins mapped that way were missing.

# %%
water_bodies.reindex(columns=["natural", "water", "osm_type", "osm_id"]).head(10)

# %%
waterways["waterway"].value_counts()

# %% [markdown]
# ## 3 · Map
#
# Features come back whole, as Overpass returns them, so long rivers run past the box;
# the map shows the box only.

# %%
MAJOR = ["motorway", "trunk", "primary", "secondary", "tertiary"]
LOCAL = ["residential", "living_street", "unclassified", "unknown"]
PATHS = ["footway", "path", "steps", "pedestrian", "cycleway", "track", "bridleway"]

fig, ax = plt.subplots(figsize=(10, 10), facecolor="#1a1a2e")
ax.set_facecolor("#1a1a2e")
hw = streets["highway"]
streets[hw == "service"].plot(color="#3a3a5c", linewidth=0.5, ax=ax)
streets[hw.isin(LOCAL)].plot(color="#4a6fa5", linewidth=0.8, ax=ax)
streets[hw.isin(PATHS)].plot(color="#e8a838", linewidth=0.6, alpha=0.85, ax=ax)
streets[hw.isin(MAJOR)].plot(color="#f0f0f0", linewidth=1.6, ax=ax)
water_bodies.plot(color="#1565c0", alpha=0.6, ax=ax)
waterways.plot(color="#4fc3f7", linewidth=1.4, ax=ax)

legend_handles = [
    mpatches.Patch(color="#f0f0f0", label="Major roads"),
    mpatches.Patch(color="#4a6fa5", label="Local streets"),
    mpatches.Patch(color="#e8a838", label="Paths and cycleways"),
    mpatches.Patch(color="#3a3a5c", label="Service"),
    mpatches.Patch(color="#4fc3f7", label="Waterways"),
    mpatches.Patch(color="#1565c0", label="Water bodies"),
]
ax.legend(
    handles=legend_handles,
    loc="lower right",
    framealpha=0.25,
    facecolor="#1a1a2e",
    edgecolor="none",
    labelcolor="white",
    fontsize=9,
)
ax.set_xlim(BBOX[0], BBOX[2])
ax.set_ylim(BBOX[1], BBOX[3])
ax.set_title("Austin, TX, from Overture Maps", color="white", fontsize=14, pad=12)
ax.set_axis_off()
plt.tight_layout()
fig.savefig("images/overture.png", dpi=110, bbox_inches="tight")
plt.show()

# %% [markdown]
# ## 4 · Releases
#
# Overture publishes a release each month, and each call reads the latest one unless
# `release` pins one, such as `release="2026-12-16.0"`; the log lines above name the
# release read. Overture keeps a release public for about 60 days, so a pinned release
# stops working after that and raises `tiny_osm.OvertureError`:

# %%
try:
    tiny_osm.fetch(
        *BBOX, osm_filter=OSMFilters.HIGHWAY, source="overturemaps", release="2026-01-14.0"
    )
except tiny_osm.OvertureError as exc:
    print(exc)

# %% [markdown]
# `fetch` finds a release and its files through Overture's STAC catalog and file index,
# and reads each release's index once per process. When the index fails, `fetch`
# reads every file of the layer from Overture's S3 bucket, about 10 s for streets, if
# the release is under 60 days old. After an index answer of 404 or 410 the catalog must
# also list the release. When the catalog and the index both fail, an unpinned call
# raises `OvertureError`, unless an earlier call in the process read the newest
# release's index, and a pinned one still reads the files unless the index answered 404
# or 410.
#
# Only the three presets work with this source. Another filter, or an Overpass-only
# argument (`servers`, `include_node_ids`, `date`, `cache_dir`), raises
# `tiny_osm.ValidationError`:

# %%
try:
    tiny_osm.fetch(*BBOX, osm_filter='["leisure"="park"]', source="overturemaps")
except tiny_osm.ValidationError as exc:
    print(exc)
