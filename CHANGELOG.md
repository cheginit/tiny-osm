# What's New

The changes in each release, by kind. towncrier builds each release's section from the
news fragments that pull requests add to `changes/`. This project follows
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

<!-- towncrier release notes start -->

## v0.5.0 (2027-01-02)

This release reads Overture Maps again while Overture's file index answers 404 or 410,
and rounds every bounding box to 6 decimals (about 0.1 m). Without a working index, an
Overture release of 60 days or more now raises `tiny_osm.OvertureError`, and a box
thinner than the rounding raises `tiny_osm.ValidationError`. With `cache_dir` set, a box
passed with more than 6 decimals, or one over 2,500 km², may fetch its answer once more.

### New Features

- `fetch()` rounds the bounding box to 6 decimals (about 0.1 m), so a box passed with
    float noise, such as `-97.74310000012345` or a `numpy.float32`, sends the same query
    as the rounded box and shares its cache entry. The edges between the tiles of a
    large box are rounded too. A cached answer is fetched again only where the rounding
    changes its query ([#34](https://github.com/cheginit/tiny-osm/pull/34)).

### Bug Fixes

- `fetch(..., source="overturemaps")` reads the release's files from Overture's S3
    bucket when Overture's file index answers 404 or 410, as it did on 2027-01-02 for
    every public release, if the catalog lists the release. It raised
    `tiny_osm.OvertureError` before. When the index fails in any way, a release of 60
    days or more now raises `tiny_osm.OvertureError`, since Overture may be deleting its
    files ([#35](https://github.com/cheginit/tiny-osm/pull/35)).

## v0.4.0 (2026-12-17)

This release adds Overture Maps as a second source for the street, waterway, and
water-body presets. `fetch(..., source="overturemaps")` reads Overture's OSM-derived
GeoParquet release through the new `overturemaps` extra and sends no Overpass query, and
a new example notebook shows it over Austin, TX.

### New Features

- `fetch(..., source="overturemaps")` reads `OSMFilters.HIGHWAY`,
    `OSMFilters.WATER_BODY`, and `OSMFilters.WATERWAY` from the public GeoParquet
    release of Overture Maps, which is built from OSM, with no Overpass query. It needs
    the new `overturemaps` extra (`pip install "tiny-osm[overturemaps]"`), reads the
    latest release unless `release` pins one, and raises the new
    `tiny_osm.OvertureError` when a release cannot be read
    ([#27](https://github.com/cheginit/tiny-osm/pull/27)).

### Documentation

- A new example notebook, "Overture Maps as the source", reads streets, waterways, and
    water bodies over Austin, TX with `source="overturemaps"` and shows what the
    features carry and how a release is chosen
    ([#27](https://github.com/cheginit/tiny-osm/pull/27)).

## v0.3.0 (2026-12-15)

This release rebuilds multipolygon assembly as an even-odd fill on the 1e-7 degree grid,
cuts features at the antimeridian, adds way node ids, and sends fewer and smaller
Overpass queries. VK Maps replaces overpass.private.coffee as the second default server.

### New Features

- `fetch(..., include_node_ids=True)` adds each way's OSM node ids, in the order of its
    coordinates, as the `osm_nodes` property, so a street or waterway network can join
    ways by shared nodes ([#16](https://github.com/cheginit/tiny-osm/pull/16)).
- A way or relation whose longitudes jump across the antimeridian is cut there into a
    `MultiLineString` or `MultiPolygon` with parts on each side, as RFC 7946 asks.
    Features that OSM splits at the meridian are unchanged
    ([#18](https://github.com/cheginit/tiny-osm/pull/18),
    [#19](https://github.com/cheginit/tiny-osm/pull/19)).

### Breaking Changes

- A server URL with port 0, no usable host, or an entry that is not a string raises
    `ValidationError` ([#16](https://github.com/cheginit/tiny-osm/pull/16),
    [#17](https://github.com/cheginit/tiny-osm/pull/17),
    [#18](https://github.com/cheginit/tiny-osm/pull/18)).
- A geometry with a coordinate outside WGS84, missing, or not a number is dropped, and
    an OSM tag named `osm_nodes` is dropped from every feature
    ([#17](https://github.com/cheginit/tiny-osm/pull/17)).
- Multipolygon and boundary relations are filled by the even-odd rule over all their
    rings, computed exactly on the 1e-7 degree grid. The output is always valid and the
    same for every member order, way direction, and way split. Geometry can differ from
    0.2.0 for relations whose members overlap, repeat, dangle, cross, or split a ring
    ([#17](https://github.com/cheginit/tiny-osm/pull/17)).
- Answers cached by 0.2.0 are fetched again once, since every query's text changed
    ([#20](https://github.com/cheginit/tiny-osm/pull/20)).
- VK Maps (maps.mail.ru) replaces overpass.private.coffee as the second default server.
    overpass.private.coffee has answered every query with an error page since at least
    2026-12-10. A query with `date` timed out on VK Maps, so a dated fetch that reaches
    it fails over ([#24](https://github.com/cheginit/tiny-osm/pull/24)).

### Bug Fixes

- A failed fetch frees the answers and frames it held
    ([#16](https://github.com/cheginit/tiny-osm/pull/16),
    [#17](https://github.com/cheginit/tiny-osm/pull/17)).
- The `/status` page is found from the parsed server path and keeps its query string
    ([#17](https://github.com/cheginit/tiny-osm/pull/17)).
- A 429 now starts the cooldown even when its body cannot be decoded or its stream fails
    to close, and the cooldown holds back every URL of that server, whatever its
    spelling ([#17](https://github.com/cheginit/tiny-osm/pull/17)).
- Server credentials and query strings are masked in logs and error messages
    ([#17](https://github.com/cheginit/tiny-osm/pull/17)).
- A cached answer that reports an error is fetched again
    ([#17](https://github.com/cheginit/tiny-osm/pull/17)).
- An error answer with a blank message is reported as such
    ([#18](https://github.com/cheginit/tiny-osm/pull/18)).
- Spellings of one server URL share one cache entry, while different accounts and paths
    keep their own ([#18](https://github.com/cheginit/tiny-osm/pull/18),
    [#19](https://github.com/cheginit/tiny-osm/pull/19)).
- An iterator passed as `servers` is read once
    ([#19](https://github.com/cheginit/tiny-osm/pull/19)).

### Performance

- Each Overpass answer is converted as it arrives, so a multi-tile fetch holds one raw
    answer at a time ([#16](https://github.com/cheginit/tiny-osm/pull/16)).
- Relation assembly takes time linear in the size of the relation, including for many
    overlapping or repeated ways ([#17](https://github.com/cheginit/tiny-osm/pull/17)).
- A box over 2,500 km² splits into the fewest tiles under that cap: a box 2.5 times the
    cap takes 3 queries, where it took 4
    ([#20](https://github.com/cheginit/tiny-osm/pull/20)).
- A list of tag filters goes out as one query per tile: `OSMFilters.WATER_BODY` took
    four queries per tile and now takes one
    ([#20](https://github.com/cheginit/tiny-osm/pull/20)).
- Ways come back without their node lists unless `include_node_ids=True`, which shrank a
    12.0 MB answer to 10.3 MB ([#20](https://github.com/cheginit/tiny-osm/pull/20)).

### Documentation

- The contributing guide explains how to develop against recorded Overpass answers with
    a local replay server ([#24](https://github.com/cheginit/tiny-osm/pull/24)).
- The design record covers the even-odd assembly, the antimeridian cut, and the query
    layout (D-03, D-04, D-05, D-16, D-17).

### Internal Changes

- The source distribution ships only the package, tests, changelog, and authors, and the
    changelog is written by hand ([#13](https://github.com/cheginit/tiny-osm/pull/13),
    [#25](https://github.com/cheginit/tiny-osm/pull/25)).
- The offline tests run on every core with pytest-xdist, and the run time checks run
    alone after them ([#21](https://github.com/cheginit/tiny-osm/pull/21),
    [#24](https://github.com/cheginit/tiny-osm/pull/24)).
- A test checks relation fill against regions built independently with shapely, and an
    offline test runs `fetch()` over HTTP against recorded answers
    ([#22](https://github.com/cheginit/tiny-osm/pull/22),
    [#24](https://github.com/cheginit/tiny-osm/pull/24)).
- The multipolygon engine is split into the `_grid`, `_index`, `_stitch`, `_fill`, and
    `_antimeridian` modules ([#23](https://github.com/cheginit/tiny-osm/pull/23)).

## v0.2.0 (2026-12-11)

### Added

- Decode with msgspec when it is installed by @cheginit in
    [#11](https://github.com/cheginit/tiny-osm/pull/11)
- Convert type=boundary relations to polygons by @cheginit
- Cache Overpass answers on disk with cache_dir= by @cheginit
- Fetch OSM as of a past date with date= by @cheginit
- Return tagged nodes as Point features with include_nodes by @cheginit
- Fail over to the next mirror on a redirect, 403, or 406 by @cheginit in
    [#7](https://github.com/cheginit/tiny-osm/pull/7)
- Raise ValidationError, a ValueError, for invalid fetch arguments by @cheginit
- Choose Overpass servers with a servers argument or TINY_OSM_SERVERS by @cheginit
- Drop support for Python 3.11 (**breaking**) by @cheginit

### Changed

- Drop the optional orjson decoder by @cheginit
- Assemble multipolygons in near-linear time by @cheginit
- Split osm_fetch into \_transport and \_query modules by @cheginit
- Switch the HTTP client from httpx to httpx2 by @cheginit in
    [#1](https://github.com/cheginit/tiny-osm/pull/1)
- Apply pyproject-fmt 2.31.4 formatting by @cheginit

### Fixed

- Key the answer cache on the servers as well as the query by @cheginit in
    [#10](https://github.com/cheginit/tiny-osm/pull/10)
- Keep the most complete duplicate copy that converts by @cheginit
- Let typing.get_type_hints resolve fetch annotations by @cheginit
- Reject an empty cache_dir with ValidationError by @cheginit
- Classify closed ways with the full polygon-features table by @cheginit
- Name the last failure in the OverpassError message by @cheginit
- Keep a nested loop's role inside a ring of the other role by @cheginit in
    [#8](https://github.com/cheginit/tiny-osm/pull/8)
- Cut a shell-edge hole whose shared edge is split differently by @cheginit
- Make a loop nested in its sibling loop a hole by @cheginit
- Stop querying a mirror whose status page answered 403 or 406 by @cheginit
- Stop retrying a mirror that answered 403 or 406 for a query by @cheginit
- Wind polygon rings per RFC 7946 by @cheginit
- Keep osm_type and osm_id over OSM tags of the same name by @cheginit
- Keep every tile under the area cap and on the bbox edges by @cheginit
- Cut a hole that shares an edge with its shell into the shell by @cheginit
- Compute ring area relative to its first vertex to keep precision by @cheginit
- Split a closed member that passes through a vertex twice by @cheginit
- Cap the wait for an announced Overpass slot at 60 s by @cheginit
- Keep the complete copy of an element seen in several responses by @cheginit
- Key servers by their normalized URL and reject malformed ones by @cheginit
- Restore console logging after file_only and write log files in UTF-8 by @cheginit
- Read the Overpass slot line after the rate-limit line by @cheginit
- Try a free mirror before waiting on one whose status just answered 429 by @cheginit
- Keep the caller's server order once a 429 cooldown expires by @cheginit
- Fail over on decoding and redirect-loop errors by @cheginit
- Fail over when a mirror answers JSON that is not an object with elements by @cheginit
- Reject server entries that are not http or https URLs and drop duplicates by @cheginit
- Reject non-finite or out-of-range bounding boxes with ValidationError by @cheginit
- Drop a way or member whose geometry has a missing node by @cheginit
- Keep closed water areas tagged with a line waterway as polygons by @cheginit
- Keep multipolygon rings that share a vertex apart by @cheginit
- Put each multipolygon hole in the innermost shell that holds it by @cheginit
- Fail over when an Overpass JSON answer reports an error by @cheginit in
    [#3](https://github.com/cheginit/tiny-osm/pull/3)
- Ship py.typed so type checkers read the annotations by @cheginit
- Wait 30 s before querying a mirror again after it answers 429 by @cheginit
- Try the next mirror when one answers 200 with an HTML error page by @cheginit

## v0.1.0 (2026-04-16)

### Added

- Single-function API (`fetch`) to retrieve OSM data as GeoJSON FeatureCollections
- Predefined Overpass QL filters via `OSMFilters` (HIGHWAY, WATERWAY, WATER_BODY)
- Support for any custom Overpass QL tag-filter string
- Automatic bounding box subdivision into tiles for large queries
- Multi-mirror retry with automatic failover across Overpass API endpoints
- Full GeoJSON assembly: ring stitching, hole assignment, polygon-feature rule tree
- Element deduplication across tile boundaries
- Module-level HTTP connection pooling for TLS reuse across `fetch` calls
- Configurable logging via `configure_logger`
