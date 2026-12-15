# Changelog

All notable changes to this project will be documented in this file. The format is based
on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.3.0] - 2026-12-15

### Added

- **geojson**: Fill multipolygons by the even-odd rule over their rings by @cheginit
- Add way node ids on request with include_node_ids by @cheginit

### Changed

- **geojson**: Give names shared across modules public names by @cheginit in
    [#23](https://github.com/cheginit/tiny-osm/pull/23)
- **geojson**: Split the multipolygon engine into focused modules by @cheginit
- **query**: Leave way node lists out unless node ids are requested by @cheginit
- **query**: Split a large box into the fewest tiles under the cap by @cheginit
- **query**: Send a filter list as one query per tile by @cheginit
- **geojson**: Find the outer chains at a crossing by their x range by @cheginit
- **geojson**: Read a way once and check it for a jump once by @cheginit
- **geojson**: Node each distinct edge once, however many ways repeat it by @cheginit
- **geojson**: Keep point-location states only for edges on the sweep line by @cheginit
- **geojson**: Place holes by a sweep when shell boxes overlap heavily by @cheginit
- **geojson**: Locate points from the sweep's edge states by @cheginit
- **geojson**: Keep the sweep line in blocks of sorted segments by @cheginit
- **geojson**: Skip walking adjacent chains of a ring that meet only at their joint by
    @cheginit
- **geojson**: Store each hot pixel once per edge when snap rounding by @cheginit
- **geojson**: Sweep for contacts when ring and chain boxes overlap heavily by @cheginit
- **geojson**: Drop the float filters and rational paths from the predicates by
    @cheginit
- **geojson**: Scan a ring's chains until it has answered several points by @cheginit
- **geojson**: Keep the face state of the even-odd fill at a constant size by @cheginit
- **geojson**: Index chains by x extent for point-in-ring tests by @cheginit
- **geojson**: Stop classifying nested loops while stitching rings by @cheginit
- **geojson**: Check a point with one lookup per coordinate by @cheginit
- **geojson**: Skip shells whose box cannot hold the hole by @cheginit
- **geojson**: Sweep hole boxes along the axis they cross fewer rows in by @cheginit
- **geojson**: Find edges through a point with an interval tree per band by @cheginit
- **geojson**: Detect a gap enclosed by merged holes by area by @cheginit
- **geojson**: Sweep hole boxes in rows when looking for shared edges by @cheginit
- **geojson**: Keep shell indexes when re-sorting after a cut by @cheginit
- **geojson**: Stitch ways at a shared endpoint in linear time by @cheginit
- **geojson**: Find edges through a point by x extent within a band by @cheginit
- Drop a dash from a transport comment by @cheginit
- Convert each Overpass answer as it arrives by @cheginit

### Fixed

- **transport**: Make VK Maps the second default mirror in place of private.coffee by
    @cheginit
- **query**: Split a box an exact multiple of the cap into that many tiles by @cheginit
- **geojson**: Keep node ids on a way the antimeridian cut leaves whole by @cheginit
- **geojson**: Leave edges that cancel out of the antimeridian gap search by @cheginit
- **geojson**: Cut an area at a meridian no edge spans by @cheginit
- **cache**: Drop only an empty password and skip escapes after a stray percent by
    @cheginit
- **geojson**: Round a line cut at the antimeridian as an area cut by @cheginit
- **geojson**: Move only ways joined to a jump across the antimeridian by @cheginit
- **geojson**: Treat an inner crossing on an outer ring as on the boundary by @cheginit
- **transport**: Read a servers iterator once by @cheginit
- **cache**: Keep userinfo and escaped dots in the cache key by @cheginit
- **geojson**: Cut features that jump across the antimeridian by @cheginit in
    [#18](https://github.com/cheginit/tiny-osm/pull/18)
- **geojson**: Count a crossing within a role as a meeting by @cheginit
- **cache**: Share one cache entry across spellings of a server URL by @cheginit
- **transport**: Name an error answer with a blank message by @cheginit
- **transport**: Reject a server entry that is not a string by @cheginit
- **geojson**: Hold inner rings by their corners by @cheginit
- **geojson**: Let a complete copy that cancels beat incomplete ones by @cheginit
- **geojson**: Cancel an edge that one way runs out and back over by @cheginit
- **geojson**: Hold inner rings by the parity-reduced outer rings by @cheginit
- **geojson**: Log only the dropped part of an open walk and word its turns by @cheginit
- **geojson**: Hold inner rings by vertices on any outer way by @cheginit
- **geojson**: Cancel overlapping relation edges by parity before stitching by @cheginit
- **geojson**: Word the debug logs for dropped relation paths by @cheginit
- **geojson**: Stitch relation rings by their geometry alone by @cheginit
- **geojson**: Drop relation edges that lie on no ring before stitching by @cheginit
- **geojson**: Drop member ways given twice before stitching by @cheginit
- **transport**: Give every spelling of an IP address one cooldown by @cheginit
- **transport**: Reject a server URL that has no usable cooldown key by @cheginit
- **transport**: Keep an error status when the stream fails to close by @cheginit
- **transport**: Find the status page from the parsed URL path by @cheginit
- **transport**: Hold back every URL of a server after its 429 by @cheginit
- **transport**: Build the status URL from the path and keep its query by @cheginit
- **transport**: Count a 429 whose body cannot be decoded by @cheginit
- **geojson**: Hold inner rings and clip to the outer cover per block of rings by
    @cheginit
- **geojson**: Snap round crossings that fall off the grid by @cheginit
- **geojson**: Assemble relations on the integer 1e-7 degree grid by @cheginit
- **geojson**: Test edges that cross within rounding error exactly by @cheginit
- **geojson**: Order edges at one float angle around a vertex exactly by @cheginit
- **geojson**: Track each outer ring in the face state as a sparse set by @cheginit
- **geojson**: Split edges only where they cross exactly by @cheginit
- **geojson**: Let only a relation copy with an outer ring win as empty by @cheginit
- **geojson**: Let a complete relation that fills nothing beat incomplete copies by
    @cheginit
- **geojson**: Test a ring vertex on its own edge exactly by @cheginit
- **geojson**: Put one crossing point where edges on one line cross an edge by @cheginit
- **transport**: Mask server credentials and queries in logs and errors by @cheginit
- **geojson**: Treat a point with a missing or non-numeric coordinate as invalid by
    @cheginit
- **geojson**: Reserve osm_nodes over an OSM tag of that name by @cheginit
- **geojson**: Drop geometries with coordinates outside WGS84 by @cheginit
- **cache**: Refetch a cached answer that reports an error by @cheginit
- **transport**: Free the frames a failed query holds by @cheginit
- **geojson**: Split at point contacts when hole vertices lie inside by @cheginit
- **geojson**: Place holes again after each cut until none cuts by @cheginit
- **transport**: Keep percent-encoded server paths as given by @cheginit
- **geojson**: Split a shell at the points where a hole meets it by @cheginit
- **geojson**: Group shared hole edges only within one shell by @cheginit
- **transport**: Free the answers a failover frame holds on success by @cheginit
- **transport**: Treat an empty server path as the root path by @cheginit
- Keep way node ids aligned with rewound polygon rings by @cheginit
- **geojson**: Test edge midpoints only for a hole with area by @cheginit
- **geojson**: Merge only holes that lie in one shell by @cheginit
- **geojson**: Place a hole whose vertices all lie on its shell by @cheginit
- **geojson**: Find hole vertices on sloping shell edges by @cheginit
- **geojson**: Merge relation holes that share an edge by @cheginit
- **transport**: Report a /status refusal as the failure that ended the query by
    @cheginit
- **transport**: Reject port 0 in a server URL by @cheginit
- **transport**: Drop the URL fragment when normalizing a server by @cheginit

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
[0.3.0]: https://github.com/cheginit/tiny-osm/compare/v0.2.0...v0.3.0
