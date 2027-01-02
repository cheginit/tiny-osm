# Design decisions

This page records the design decisions behind `tiny-osm`, the mistakes that shaped them,
and the questions still open. Contributors and coding agents check it before proposing a
design change and update it in the same change that makes or reverses a decision.

## Maintaining this page

- Search here before deciding. If a decision (`D-`) or lesson (`L-`) covers the case,
    follow it, or argue against it with evidence it does not already account for.
- A new decision gets a `D-` entry with its date. A mistake worth not repeating gets an
    `L-` entry that names the test or CI job catching it, since a comment or a manual
    step fires on nothing.
- Record a decision only when it is hard to reverse: a public name, a wire format, a
    dependency, or a rule other code relies on. A choice that one commit can undo
    without breaking a caller gets no entry.
- To reverse a decision, set the old entry's status to `superseded by D-NN` and keep its
    text.
- An answered question (`Q-`) becomes a `D-` entry, and the question's status becomes
    `answered by D-NN`.
- Some decisions have a one-line summary under "Design rules" in `AGENTS.md`. Update
    that line in the same change.
- Never renumber. New entries take the next free number.
- D-03, D-04, and D-09 predate this page (release 0.1.0, April 2026) and carry no
    individual dates.

Each decision lists its status, the decision, why, what was rejected, and its limits.

## Scope

`tiny-osm` fetches OpenStreetMap ways and relations, and on request tagged nodes, for a
bounding box from the Overpass API and returns GeoJSON that `geopandas` and other
readers take as is. It targets constrained installs (AWS Lambda, slim containers, CI
runners) where `osmnx` and its dependency stack are too heavy, and it covers street
networks, waterways, water bodies, and any other Overpass tag filter. On request it
reads the street, waterway, and water-body presets from Overture Maps' OSM-derived
GeoParquet release (D-18).

## Decisions

### D-01: One runtime dependency, httpx2

- **Status:** accepted, 2026-12-10; optional decoder changed to msgspec 2026-12-11; the
    `overturemaps` extra added 2026-12-17 (D-18).
- **Decision:** `httpx2`, Pydantic's maintained fork of httpx, is the only runtime
    dependency. `msgspec` decodes responses when it is installed, and the standard
    library's `json` otherwise.
- **Why:** The package exists for small installs. httpx2's 2.0 release renamed the
    package and changed no other public API.
- **Why msgspec:** on mock answers built from a real one, `json` decodes 6.3 ms per MB
    and msgspec 3.2 ms per MB, with the lowest peak memory of the three; at 250 MB that
    saves 0.8 s of the 4.5 s spent after download.
- **Rejected:** httpx, which tiny-osm used through 0.1.0. orjson as the optional
    decoder: as fast as msgspec but with the highest peak memory, and orjson 3.13.0
    carried four advisories with no fixed release (GHSA-8w9h-qcf8-jg86,
    GHSA-gxwc-9pfr-x84p, GHSA-xx49-6mph-j9xm, GHSA-x24x-6cph-g679). msgspec as a
    required dependency: the saving is small next to the download, and msgspec is still
    0.x.
- **Limits:** httpx2 verifies TLS against the operating system's trust store
    (truststore), where httpx used certifi. msgspec rejects a number beyond the float
    range, which `json` reads as infinity, so such an answer fails over to the next
    mirror; Overpass does not send one.

### D-02: Blocking API, one request at a time

- **Status:** accepted, 2026-12-10.
- **Decision:** `fetch()` is blocking, and it sends its queries (one per tile) one after
    another. No public or internal async API exists.
- **Why:** Each Overpass server limits concurrent queries per IP (overpass-api.de runs a
    slot system; ovp.dresel.systems allows four), and its operators ban IPs that keep
    querying after a 429. Most bounding boxes are one tile, and the server's query time
    dominates the wall clock.
- **Rejected:** an async API, and blocking wrappers over an async core that run tiles
    concurrently.
- **Limits:** A box that splits into many tiles takes as many sequential queries.

### D-03: GeoJSON out, no geometry library

- **Status:** accepted; relations filled by the even-odd rule on the integer grid, with
    outer and inner rings taken by block, and rings stitched from each role's noded
    edges of odd count alone, since 2026-12-14. Shapely decodes and winds the
    `source="overturemaps"` features only, since 2026-12-17 (D-18).
- **Decision:** `fetch()` returns a GeoJSON `FeatureCollection` dict built from the
    Overpass answer, which carries each way's and each relation member's coordinates
    inline (`out geom`, or `out tags geom` for ways without node ids, D-17): rings are
    stitched from member ways, wound per RFC 7946 (shells counterclockwise, holes
    clockwise), and the OSM polygon-features rules decide which closed ways are areas.
    Each feature carries `osm_type` and `osm_id` in its properties next to the OSM tags.
- **Relations:** a multipolygon or boundary relation covers the points that an odd
    number of its rings surround, outer and inner alike, provided the points lie in the
    outer cover: inside an odd number of the rings of one block of outer rings. Rings
    fall in one block when a cycle of their edges runs through both, so rings that touch
    at one vertex stay apart; a point where two rings of one role cross counts as a
    vertex they share. The inner rings of a block count together, and only when each of
    their corners, the vertices where a ring turns or meets another ring and the points
    where it crosses an inner ring, lies on an outer ring or in the outer cover; else
    they are dropped together. The outer rings here are those stitched after parity, so
    an outer path that cancels or is dropped holds no inner ring, and a vertex inside a
    straight stretch of an inner ring decides nothing. So shared shell and hole edges
    cancel, holes that share edges merge, a gap that holes enclose becomes an island, a
    hole inside a hole is an island, duplicate rings cancel, holes that fill a shell
    remove it, and a hole that touches its shell at points splits the shell. An outer
    ring inside another outer ring becomes a hole in it, as GDAL and osmium read it. The
    output is OGC-valid: rings that meet at a point stay separate rings, and no ring
    touches itself. Copies of one relation from several tiles can differ at an extract's
    edge: the copy with the fewest incomplete ring ways that converts wins, the first on
    a tie. A complete copy converts when its outer ways form a ring or when every outer
    edge cancels by parity, so it wins even when it fills nothing; a copy whose outer
    ways form no ring and do not all cancel, such as one open path, yields to any copy
    that converts.
- **Stitching:** each role's member ways are noded first: an edge splits at every vertex
    of the role's ways that lies inside it. Each noded edge is kept once when the ways
    hold it an odd number of times and dropped when they hold it an even number, as the
    fill would cancel it. The count runs across ways and within one, so a way that runs
    out and back over an edge cancels it as two ways would, and overlapping and doubled
    paths leave the edge set the fill sees. These edges form a graph of grid points.
    Every edge that lies on no cycle, a bridge, is logged and dropped: a spur, a
    branched tree of spurs, a stray path between rings, or the tail of a way that holds
    a loop. A cycle through no junction, a vertex with other than two edge ends, is a
    ring. The paths between junctions are walked from the lowest junction, each walk
    leaving on the unused path first counterclockwise from the angle -pi and taking at
    each junction the unused path nearest clockwise of the one it arrived on, the
    sharpest left turn from the direction of travel; a walk that passes a vertex twice
    splits there, so rings that touch at a vertex stay apart. After noding and parity no
    two paths leave a vertex on one ray, so this order is total. Each ring runs
    counterclockwise from its lowest vertex, and the rings come sorted. So the rings
    depend only on the noded edges of odd count: not on member order, on way direction, on
    how members split a ring, or on how they split or repeat a path that overlaps
    another.
- **Grid:** relations are assembled on the OSM grid of 1e-7 degrees. Each vertex becomes
    the integers `(round(lon * 1e7), round(lat * 1e7))`, every predicate (orientation, a
    point on an edge, the order of edges around a vertex, signed area, containment,
    boxes) is exact integer arithmetic, and the output divides by 1e7. Overpass sends at
    most 7 decimals, which come back as the same floats.
- **Antimeridian:** a way, or a relation member way, whose consecutive longitudes jump
    by more than 180 degrees crosses the antimeridian, and its feature is cut there into
    a MultiLineString or MultiPolygon whose parts each lie on one side of it, per RFC
    7946 section 3.1.9. A line ends at +/-180 at the crossing, with its latitude rounded
    half up to the grid on the edge's west-to-east order, so a line and an area cut an
    edge at one point whichever way it runs. For an area, a cut meridian is chosen in
    the widest gap, the westmost on a tie, between the longitudes that the edges span,
    where an edge that jumps spans the short way across +/-180 and an edge given an even
    number of times in one role spans nothing, and every longitude west of the cut moves
    360 degrees east. No edge spans the cut, so no ring splits there, and every cut in a
    gap gives the same fill, so edges that cancel cannot change it. The fill is
    assembled as above, each of its rings is clipped to each side of 180 degrees
    (Sutherland and Hodgman 1974), and the clipped rings, the east ones moved back, are
    filled again as outer rings, which cancels the edges the clips lay along the
    meridian twice. A feature with no such jump keeps its geometry, so features that OSM
    splits at the meridian, with nodes on +/-180, stay as they are.
- **Why:** Shapely, GEOS, and pandas would undo the small install of D-01, and
    `geopandas.GeoDataFrame.from_features` reads the dict directly. Placing each hole in
    a shell and then cutting, merging, and splitting rings case by case kept emitting
    invalid polygons or wrong areas on new inputs. The parity of the fill depends only
    on how many times each edge occurs, so member order and how the ways stitch into
    rings do not change it. Every ring of every stitching lies in one block, so the
    outer cover and the inner rings that count do not change either. Float predicates
    disagreed on knife-edge input: two edges at nearly one angle sorted in reverse
    order, a thin triangle's area rounded to zero, and edges on one decimal line crossed
    another edge at two points an ulp apart. On the integer grid none of these can
    happen. `tests/test_even_odd.py` checks the fill against a shapely reference that
    works in the same grid units.
- **Rejected:** returning a GeoDataFrame or Shapely geometries. Shapely as a runtime
    dependency for assembly: its 2.2 MB wheel pulls in numpy's 15 MB, against D-01.
    Float predicates with tolerances and exact fallbacks: each knife-edge input they
    were fixed for led to another where two of them disagreed. Holding each inner ring
    by one outer ring, and clipping to the outer rings' union: where ways stitch into
    rings more than one way, member order changed the fill. Dropping bridges and walking
    the paths of the member ways before parity: two overlapping paths that left a vertex
    on one ray tied in the angle order, so member order picked the outline (area 5 or 11
    for the same three ways), and a doubled path split into two loops and vanished with
    any inner vertex on it. Stitching member ways greedily in member order: a spur could
    take a whole ring with it, as in a square of four ways and a spur, which filled
    nothing in 48 of its 120 orders. Holding inner rings by vertices on any outer way,
    also one whose edges cancel or lie on no ring: an open outer path outside the shell
    held an inner ring around the shell, which erased the feature. Peeling the shortest
    dangling spur: length has no bearing on which edges bound the area, and a stray path
    between two rings has no dangling end.
- **Limits:** input off the grid, such as caller data or synthetic tests, snaps to the
    nearest grid point, a move of at most 5e-8 degrees (about 5 mm). Vertices that snap
    together merge, and a ring left with fewer than three distinct points is dropped.
    Edges that cross, which only invalid input has, get their crossing as a vertex when
    it falls on the grid. When a crossing among the kept rings falls off the grid, the
    kept rings are snap rounded (Hobby 1999): each vertex and rounded crossing is the
    center of a half-open unit pixel, and every edge passes through the center of each
    pixel it meets. Edges then meet only at shared vertices or overlap whole, so the
    output stays valid, but an edge can move by up to a pixel, an edge passing within
    half a unit of a vertex comes to touch it, and a part thinner than a pixel can
    vanish. Held inner rings that poke out of the outer cover keep only their part
    inside it. Validity holds on the grid: a vertex that lies exactly on another ring's
    edge in decimal degrees joins that edge, while a validator that works on the binary
    floats, such as GEOS, can see the two rings cross by less than 1e-14 square degrees.
    After noding and parity, a part of the edge graph with no bridge can still hold a
    junction where an odd number of paths meet, such as three paths between two junctions,
    and no set of rings covers every path there. The walk keeps the paths it closes
    into rings and logs and drops the rest. The noded edges of odd count alone decide
    which, by the walk's start and turn rules, so the rings, and the fill, come out the
    same for every member order, way direction, and split of the members, and for every
    split or repeat of a path that overlaps another; elsewhere every noded edge of odd
    count on a cycle lies on a kept ring. The kept rings need not be the outline the
    mapper meant: two inner rings that share a way given once keep the ring whose side
    leaves their lower shared vertex first counterclockwise from -pi. A vertex that
    noding adds inside a straight stretch stays in the output coordinates, though it
    decides nothing. Outer edges that all cancel make a copy that fills nothing, while
    outer edges that partly cancel and leave only paths on no ring make a copy with no
    outer ring, so a doubled open path wins over an incomplete copy and a doubled ring
    with a stray path does not. Edges that cross are not split for stitching; the fill
    handles them as above. Where rings of one role cross, the crossing, rounded to the
    grid, joins their blocks and is a corner of each inner ring through it whether or
    not a member has a vertex there, so a vertex on a path that cancels holds or drops
    nothing. Noding searches each role's distinct edges once, so parallel copies of an
    edge add only their own length. The ways are noded, with one more search for
    contacts over them, only when stitching them as given drops an edge or the fill's
    search finds a vertex of a role inside an edge of that role; otherwise noding and
    parity would change nothing. Rings whose boxes overlap heavily are swept for
    contacts, testing only neighboring edges for crossings. The sweep line keeps its
    edges in sorted blocks of at most 512, and each edge on it carries the fill state of
    the face above it until it leaves the line, so a point reads its state from the edge
    right below it. For n edges, k vertices lying on other edges, and m points, the
    sweep makes O((n + k + m) log n) comparisons. An insert or delete shifts at most 512
    entries in one block, plus two blocks and the list of at most n / 128 blocks when a
    block splits or merges. Holes go to the smallest shell around them by comparing
    boxes. When those boxes overlap heavily, a sweep over the output rings takes, at
    each ring's lowest vertex, the edge right below its lowest edge there: the face
    above that edge lies in the edge's ring when that ring is a shell with its inside
    above, and else in the shell around that ring, in O(n log n) comparisons. When two
    edges cross, every pair of overlapping boxes is compared. An area whose edges span
    every longitude, such as a ring around a pole, leaves no gap for the antimeridian
    cut: its ways stay as given, and it comes out as one planar polygon. Canceling edges
    that overlap only in part, such as two copies of a path split at different vertices,
    still span longitudes in that search, since it runs before noding; a line is cut at
    each jump on its own and has no such limit.

### D-04: Tiles of at most 2,500 km²

- **Status:** accepted.
- **Decision:** A bounding box larger than 2,500 km² (by an equirectangular area
    estimate that takes the box's width at its latitude nearest the equator, so no tile
    exceeds the cap) splits into a grid of the fewest tiles under the cap, the squarest
    on a tie, that ends on the box's own edges: a box 2.5 times the cap takes 3 tiles.
    The edges between tiles are rounded to 6 decimals, like the box itself (D-12), which
    can put a tile about a millionth over the cap. Each tile is one query, the union of
    the tag filters given, and the answers merge and deduplicate by `(type, id)` before
    assembly.
- **Why:** Large Overpass queries hit the server's memory and time limits; a way that
    crosses a tile edge comes back from both tiles. On 2026-12-14 overpass-api.de spent
    32 to 39 s on each query whatever its size, so a tile sends one query for all its
    filters: four filters cost one of those waits.

### D-05: Caller-chosen mirrors

- **Status:** accepted, 2026-12-10; second default changed to VK Maps 2026-12-14.
- **Decision:** `fetch(..., servers=[...])` names the Overpass interpreter URLs to try
    in order. Without it, the comma-separated `TINY_OSM_SERVERS` environment variable
    applies, and without that, overpass-api.de then VK Maps (maps.mail.ru). An empty
    list raises `ValidationError` (D-12).
- **Why:** On 2026-12-10 both defaults failed (overpass-api.de at capacity,
    overpass.private.coffee with its database down) while VK Maps (maps.mail.ru) and the
    North America server at ovp.dresel.systems answered, and callers had no way to
    switch. On 2026-12-14 overpass.private.coffee still answered every query with an
    HTML page reporting its database missing, while VK Maps answered a small query in
    9.4 s, so VK Maps took its place.
- **Rejected:** a hard-coded list.
- **Limits:** A regional server answers a query outside its extract with valid, empty
    JSON, so the failover of D-06 never moves past it. A query with `date` timed out on
    VK Maps after 56 s (2026-12-14), which counts as a failure (D-13), so a dated fetch
    that falls over to it loses that minute and never gets current data in place of the
    date.

### D-06: Failover across mirrors, then a round backoff

- **Status:** accepted, 2026-12-10.
- **Decision:** A 3xx, a 403, a 406, a 429, a 5xx, a transport, decoding, or
    redirect-loop error, or a 200 whose body is not JSON moves the query to the next
    mirror at once; the non-JSON case logs the page's `Error:` line. When every mirror
    fails in a round, the query waits 55 s and tries again, for at most three rounds.
    From the second round on, each mirror's `/status` page is polled for a free slot
    first, for at most 60 s, and an announced slot is waited for for at most 60 s. A
    mirror that answered 403 or 406, from `/interpreter` or `/status`, gets no more
    tries for that query, and when every mirror has, the query fails without the round
    wait. Any other 4xx, such as a 400 for a malformed query, raises at once.
- **Why:** overpass-api.de's 504s come back in seconds, so trying another mirror beats
    waiting on the same one; a mirror with its database down answers 200 with an HTML
    page (L-01). A redirect, a 403, or a 406 (an agent ban) is about one mirror, and the
    next one may answer; a 400 means the query itself is wrong on every mirror.

### D-07: Thirty seconds after a 429

- **Status:** accepted, 2026-12-10.
- **Decision:** A mirror that answers 429, from `/interpreter` or from `/status`, gets
    no query for 30 s. The cooldown is per server (scheme, host, and port), so every URL
    of one server shares it, and it lives for the process, so later queries start with
    the other mirrors and wait out the rest of the 30 s only when no other mirror is
    left.
- **Why:** The overpass-api.de operators ban IPs that ignore a 429 and ask for at least
    30 s before the next query
    ([forum thread](https://community.openstreetmap.org/t/blocked-ip-on-overpass-api/146883)).

### D-08: Identify the client

- **Status:** accepted, 2026-12-10.
- **Decision:** Every request sends `User-Agent` and `Referer` set to
    `tiny-osm (https://github.com/cheginit/tiny-osm)`.
- **Why:** overpass-api.de bans default agents: on 2026-12-10 it answered curl's default
    agent with "Your queries are permanently banned" while it answered the `tiny-osm`
    agent normally, and the operators name the default python-requests agent as banned.

### D-09: A private logger

- **Status:** accepted.
- **Decision:** The `tiny_osm` logger does not propagate to the root logger, and
    `configure_logger()` sets its console level and an optional log file.
- **Why:** Retry and failover messages stay out of the caller's logs unless asked for.

### D-10: PyPI packages and wheels only

- **Status:** accepted, 2026-12-10; Linux floor dropped 2026-12-11.
- **Decision:** Python packages come from PyPI; `[tool.pixi.dependencies]` holds only
    system libraries. `pixi.lock` pins no sdist outside `ALLOWED` in
    `scripts/lock_sdists.py`, which `pixi r lint` runs. The platform floor is macOS 14
    on Apple Silicon; Linux uses pixi's default glibc 2.28, and Intel macOS is not a
    platform.
- **Why:** pyproj 3.8.0 ships macOS wheels from macOS 14 (arm64) and 15 (x86_64), and
    turbohtml 1.16.5 ships no Intel macOS wheel. A glibc 2.39 floor existed only for
    orjson's Python 3.15 Linux wheel; with orjson gone, the lock at glibc 2.28 pins no
    sdist. Below those floors pixi builds the sdist, which needs a toolchain the user
    may lack.
- **Test-only packages:** shapely, in the `test` group, is the reference that
    `tests/test_even_odd.py` checks relation assembly against. In `src/` only
    `_overture.py` imports it, as part of the `overturemaps` extra (D-03, D-18).
- **Limits:** The environments do not install on Intel Macs.

### D-11: One module owns HTTP

- **Status:** accepted, 2026-12-10.
- **Decision:** `src/tiny_osm/_transport.py` is the only module that imports `httpx2`.
    It holds the mirror list, the pooled clients, failover, backoff, and the cooldown
    (D-05 to D-08), and its `get` reads Overture's STAC catalog and file index (D-18).
    `_query.py` holds the bounding-box tiling and query building, `osm_fetch.py` holds
    the public `fetch()` and `OSMFilters`, and `_overture.py` reads Overture's files
    through pyarrow's S3 client.
- **Why:** Swapping the HTTP library, or a test mocking the wire, touches one file.

### D-12: `ValidationError` for bad arguments

- **Status:** accepted, 2026-12-10; rounding added 2027-01-02.
- **Decision:** An invalid bounding box, an empty `servers` list, or a server that is
    not an http or https URL raises `tiny_osm.ValidationError`, a `ValueError` subclass,
    before any request goes out. A bounding box is invalid when a value is not finite, a
    longitude lies outside [-180, 180] or a latitude outside [-90, 90], or left is not
    below right or bottom not below top. `fetch` takes degrees of longitude and latitude
    and rounds them to 6 decimals before this check, for both sources.
- **Why:** Callers can tell their own mistake from a server failure (`OverpassError`),
    and code that catches `ValueError` keeps working. Six decimals are about 0.1 m, so
    the digits past them are float noise, which would give one box several query texts
    and cache entries (D-16).

### D-13: A JSON error answer is a mirror failure

- **Status:** accepted, 2026-12-10.
- **Decision:** A 200 whose JSON has an `error` key, or a `remark` that starts with
    `runtime error`, or is not an object with an `elements` list, counts as a failure of
    that mirror under D-06: the error is logged and the next mirror tried, and its
    elements are dropped. Any other `remark` passes through with the answer.
- **Why:** A timed-out query on ovp.dresel.systems came back on 2026-12-10 as HTTP 200
    with `"elements": []` and
    `"remark": "runtime error: Query timed out in \"query\" at line 1 after 2 seconds."`,
    which `fetch()` returned as a valid empty result. Another mirror may have the time
    or memory the query needs, and a ban on one mirror says nothing about the next.
- **Rejected:** returning the partial elements with a warning, which leaves a caller who
    reads no logs with silently incomplete data.
- **Limits:** A query too large for every mirror ends in `OverpassError` after three
    rounds; the caller then needs a smaller bounding box.

### D-14: Nodes only on request

- **Status:** accepted, 2026-12-10.
- **Decision:** `fetch(..., include_nodes=True)` adds a `node` statement to each query,
    and each tagged node becomes a `Point` feature. The default, `False`, queries ways
    and relations only.
- **Why:** Shops, restaurants, and other points of interest are mostly mapped as nodes,
    so a ways-only query misses them. The presets match nodes too (`highway=crossing`,
    `waterway=dam`), and callers that build networks from them expect lines and areas
    only.
- **Rejected:** querying nodes always, which adds points to every preset's answer.

### D-15: A snapshot date

- **Status:** accepted, 2026-12-10.
- **Decision:** `fetch(..., date=...)` takes an ISO 8601 string, a `date`, or a
    `datetime`, reads a time without a zone as UTC, and adds Overpass's
    `[date:"YYYY-MM-DDThh:mm:ssZ"]` setting to each query. A malformed date, one before
    2012-09-12 06:55 UTC, or one in the future raises `ValidationError` (D-12).
- **Why:** The same call on another day returns different features, so a model built
    from OSM cannot be rebuilt without a fixed snapshot. Overpass rejects any other date
    format with HTTP 400 (probed on maps.mail.ru, 2026-12-10), and the Overpass QL guide
    says an earlier date returns the 2012-09-12 state without saying so.
- **Limits:** History queries run slower: on 2026-12-10 a 2013 restaurant count timed
    out on maps.mail.ru while the same query without a date answered at once.

### D-16: An opt-in answer cache on disk

- **Status:** accepted, 2026-12-10; key amended 2026-12-11.
- **Decision:** `fetch(..., cache_dir=...)`, or the `TINY_OSM_CACHE_DIR` environment
    variable when the argument is absent, keeps each query's complete answer as
    `<sha256 of the sorted server list and the query>.json` in that directory, written
    through a temporary file and renamed into place. A later identical query to the same
    servers, in any order, reads the file and sends no request. An empty password and
    the spelling of a percent escape do not count (RFC 3986 6.2.2), except that an
    escaped `.` stays escaped, since decoding it can form a dot segment that names
    another path; a URL with a path, no fragment, and neither keeps the key it had in
    0.2.0. An unreadable file, or one that a mirror's answer would fail as an error
    (D-13), is logged and fetched again. Entries never expire. A change to the query
    text, such as one query per tile and lean way output (D-04, D-17), misses every
    entry written before it once; rounding the box (D-12) misses only the entries whose
    query it changed. Without either setting nothing is cached.
- **Why:** Reruns in CI, notebooks, and Lambda repeat the same queries, and every repeat
    spends a slot on a shared server (D-07). The query text holds the bounding box,
    filter, node choice, and date. The servers belong in the key because a regional
    server answers outside its extract with a valid empty answer (D-05): keyed on the
    query alone, that empty answer would survive a switch to a global server.
- **Rejected:** keying on the query alone, which serves one server's answer after the
    caller has chosen others; an expiry time, which needs a staleness rule nobody has
    asked for; the `date` setting (D-15) makes an entry that cannot go stale.
- **Limits:** An undated entry keeps the OSM state of the day it was fetched until the
    caller deletes it.

### D-17: Way node ids on request

- **Status:** accepted, 2026-12-13.
- **Decision:** `fetch(..., include_node_ids=True)` adds `osm_nodes`, the way's node ids
    in order, to the properties of each feature built from a way. Relation features get
    none. The default, `False`, leaves properties as before. The name is reserved: an
    OSM tag called `osm_nodes` is dropped from every feature.
- **Why:** Ways that meet share a node id, so a caller building a street or waterway
    network can join them by id without snapping coordinates. `out geom` sends each
    way's `nodes` beside its `geometry` (probed on overpass-api.de, 2026-12-13); without
    node ids the query asks ways for `out tags geom`, which leaves `nodes` out and
    shrank a 12.0 MB highway answer to 10.3 MB with the same features (2026-12-14). A
    query with node ids is a different query, so it has its own cache entry (D-16).
- **Rejected:** adding `osm_nodes` always, which grows every feature by one integer per
    vertex for callers that never read it, the same reason D-14 keeps nodes opt in.
- **Limits:** `osm_nodes[i]` is the node at the feature's coordinate `i`, so the first
    id repeats at the end of a closed way and the list reverses with a Polygon ring that
    RFC 7946 winding reverses. A way whose `nodes` is not a list of integers as long as
    its geometry gets no `osm_nodes`, nor does a way cut at the antimeridian (D-03),
    since the cut adds coordinates that no node holds.

### D-18: Overture Maps as a second source for the presets

- **Status:** accepted, 2026-12-17; since 2027-01-02 an index answer of 404 or 410 no
    longer means by itself that the release is gone, and without the index a release of
    60 days or more raises.
- **Decision:** `fetch(..., source="overturemaps")` reads the presets from Overture
    Maps' public GeoParquet release on S3 through the `overturemaps` extra, pyarrow and
    shapely, which only `_overture.py` imports. `OSMFilters.HIGHWAY` reads `segment`
    features of subtype `road`, with the road class as `highway`.
    `OSMFilters.WATER_BODY` and `OSMFilters.WATERWAY` read `water` features and keep
    those whose `source_tags`, the OSM tags, pass the preset's own Overpass tag clauses.
    Any other filter, and the Overpass-only `servers`, `include_node_ids`, `date`, and
    `cache_dir`, raise `ValidationError`; `include_nodes` keeps Point features. A
    feature carries `overture_id`, and `osm_type` and `osm_id` only when every
    whole-feature source is one OSM element; an OSM tag of one of those three names is
    dropped. `release` pins a release; the default is the STAC catalog's `latest`, and
    the release read is logged at `INFO`. The release's STAC file index, read once per
    process and release since a published index never changes, picks the files whose row
    box overlaps or touches the query box. A STAC request times out after 30 s. A failed
    or malformed catalog falls back to the newest release folder in the bucket. A failed
    or malformed index, or one that lists no file of the type, falls back to every file
    of the type's folder when the catalog or the caller named the release and it is
    under 60 days old by the date in its id. After an index answer of 404 or 410 the
    catalog must also list the release. Otherwise it raises `OvertureError`. Any failure
    after the request, such as invalid WKB, raises `OvertureError`, and shapely before
    2.1, which lacks `orient_polygons`, raises `ImportError` before any request.
    Features whose geometry does not touch the box are dropped, and polygons are wound
    as RFC 7946 asks.
- **Why:** The public Overpass servers allow few queries per IP (D-02, D-07), which a
    web app serving many users exceeds. On a 3 by 3 km box in Naperville, Illinois
    (-88.174340, 41.762752, -88.137668, 41.789246; 2026-12-17, release 2026-12-16.0),
    each Overture layer read in 1.7 to 2.8 s, against 32 to 39 s per Overpass query on
    2026-12-14. It gave 3,619 road segments of 370.7 km against 367.6 km of Overpass
    highways, the 16 `natural=water` ponds Overpass gives, and the same 14 waterway ways
    as an Overpass download of 2026-12-10. pyarrow and shapely with numpy weigh tens of
    megabytes, so they stay out of the default install (D-01). The water presets match
    with their own strings, so the two sources apply one rule.
- **Why the fallback checks the age, and the catalog after a 404 or 410:** on 2027-01-02
    the index answered 410 for both public releases while the bucket still held them. An
    expired release gives the same answer, and S3 may take a while to delete all its
    files, so its folder can read as a valid partial answer. A release the catalog does
    not list may still be uploading. The catalog drops a release only after its last
    file is gone (`reconcile` in OvertureMaps/stac), so the age covers deletion: the
    bucket's lifecycle rule expires each file at the first midnight UTC 60 days or more
    after its upload, which was on the release's date for both releases, so the fallback
    stops a day before the first file expires.
- **Rejected:** pyarrow and shapely as required dependencies, against D-01. Custom
    filters over the water theme: a filter for restaurants would return nothing without
    an error. The first source's `osm_id` on a segment Overture joined from several
    ways: a join on it would match the wrong way. STAC alone: on 2026-12-17
    `stac.overturemaps.org` answered 429, without Retry-After, to catalog and index
    requests from one IP for over a minute while the S3 bucket answered. Reading every
    file of the newest bucket folder when catalog and index both fail: a release still
    uploading would come back as a valid partial answer. After a 404 or 410, the
    catalog's list alone: it still names a release whose files are partly deleted.
- **Limits:** On the three US boxes checked (2026-12-17), Overture's water features held
    nothing tagged only `basin=*` or `landuse=basin`, so the Naperville box's one
    `basin=detention` pond is missing. Segments have no `lanes`, and Overture splits and
    joins OSM ways at connectors: 5,683 Overpass ways against 3,619 segments on that
    box. `highway` holds Overture's class, which uses OSM's values plus `unknown`.
    `WATERWAY` covers the waterway values Overture's water theme models: streams and
    rivers on the Naperville box, plus drains, ditches, and canals in the Austin
    example. A release stays public for about 60 days, so a pinned release stops
    working. Reading every file of a type took 9.7 s for segments against 2.5 s with the
    index. An unpinned call fails while the catalog and the index both fail, and a
    pinned one fails while the catalog fails and the index answers 404 or 410. A release
    of 60 days or more fails whenever its index does. The answer cache (D-16) covers
    Overpass only.

## Lessons

### L-01: An HTML error page aborted every fetch

A mirror with its database down answered HTTP 200 with an HTML page, and the JSON decode
error escaped the failover loop, so `fetch()` raised `OverpassError` without trying the
next mirror. `TestFetchOneQuery::test_html_200_falls_over_to_next_mirror` catches it.

### L-02: A 429 was retried at once on the next query

After a 429 from the first mirror, the next tile's query went back to that mirror with
no wait, the pattern the Overpass operators ban IPs for. `TestRateLimitCooldown` catches
it, including a 429 from `/status`.

### L-03: A timed-out query read as an empty area

Overpass reports a query timeout inside a JSON 200, and `fetch()` returned it as a valid
empty `FeatureCollection`.
`TestFetchOneQuery::test_json_error_falls_over_to_next_mirror` catches it.

## Open questions

### Q-01: Errors inside a JSON 200

- **Status:** answered by D-13, 2026-12-10.
- **Question:** Overpass reports a query timeout or memory error as JSON with a `remark`
    field and the elements it had so far, and overpass-api.de answers a banned agent
    with `{"error": ...}`. `fetch()` takes both as success, so the caller gets partial
    or empty data with no warning. Should a `remark` or `error` key raise, fail over, or
    warn?
