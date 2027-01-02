---
name: live-api
description: Use before sending any request to a live Overpass API server or to Overture's hosts, including running network-marked tests, running the example notebooks, probing a mirror's status or error pages, and writing up server behavior findings. Covers request etiquette, ban avoidance, and what evidence to keep.
---

# Working against the live Overpass servers

The Overpass servers are shared community services. overpass-api.de is run by FOSSGIS
for OSM community use and its policy rules out most commercial use; the other public
instances are listed on the
[Overpass API wiki page](https://wiki.openstreetmap.org/wiki/Overpass_API#Instances_with_global_data_coverage).
Their operators ban IPs and user agents automatically, and a ban blocks every user of
the machine.

## Etiquette

- Send the `tiny-osm` User-Agent on every request, probes included (D-08). A default
    agent such as curl's or python-requests' gets a ban notice from overpass-api.de.
    With curl, pass `-A 'tiny-osm (https://github.com/cheginit/tiny-osm)'`.
- One query at a time (D-02). Never run probes or network tests in parallel.
- After a 429, wait at least 30 s before the next query to that server (D-07). Never
    provoke a 429; test rate-limit handling against `httpx2.MockTransport` only.
- Keep probes small: a bounding box of a few hundred meters and `out ids;` or a short
    `[timeout:25]` unless the question is about large answers.
- Read `/api/status` before a burst of queries; it reports the free slots for your IP.

## Telling a ban from an outage

- A ban notice from overpass-api.de comes back as HTTP 200 with
    `{"error": "Your queries are permanently banned ..."}`, and it follows the user
    agent. Repeat the probe with the `tiny-osm` agent before concluding the IP is
    banned.
- HTTP 502 or 504 with an "at capacity" page, or a connection timeout, means the server
    is overloaded.
- HTTP 200 with an HTML `OSM3S Response` page carrying `Error: runtime error: open64`
    means the server's database is down (L-01).
- IP bans are automatic and expire; agent bans (HTTP 406) are manual, per the operators
    on the
    [OSM forum](https://community.openstreetmap.org/t/blocked-ip-on-overpass-api/146883).

## Tests and examples

- A test run reaches the servers only with `-m network` (`test-network`) or `-m ''`
    (`test-all`); `addopts` deselects network-marked tests everywhere else.
- Network tests skip when every mirror fails, so a green run may have tested nothing.
    Read the skip count.
- `pixi r nb-run` executes the example notebooks against the live servers.
- To test against one server, set `TINY_OSM_SERVERS` to its interpreter URL for that run
    (D-05).

## Overture's hosts

`source="overturemaps"` reads `stac.overturemaps.org` and Overture's public S3 bucket.
On 2026-12-17 the STAC host answered catalog and index requests from one IP with 429,
without Retry-After, for over a minute (D-18). Run live Overture checks one at a time,
and stop for a few minutes after a 429. No network-marked test reads Overture; the
`docs/examples/overture.py` notebook does.

## Writing up findings

Write each finding as a neutral, reproducible observation:

1. The request: server, query, user agent, and date.
1. What the response showed: status, a short body excerpt, and the `/api/status` lines
    for the slot count.
1. What was expected, citing the Overpass API documentation or the operators' posts.

Keep what you observed apart from what you infer from it.
