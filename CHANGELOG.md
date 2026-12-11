# Changelog

All notable changes to this project will be documented in this file. The format is based
on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.2.0] - 2026-12-11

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

## [0.1.0] - 2026-04-16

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

[0.2.0]: https://github.com/cheginit/tiny-osm/compare/v0.1.0...v0.2.0
