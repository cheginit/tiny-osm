# Security policy

## Reporting a vulnerability

Report a vulnerability in `tiny-osm` through
[private vulnerability reporting](https://github.com/cheginit/tiny-osm/security/advisories/new),
and keep it out of public issues until a fix is out. Include the version, the steps or
code that reproduce it, and what an attacker gains.

Reports that fit here include a crafted Overpass response that makes `fetch()` run code,
exhaust memory, or write outside the caller's process, and a `TINY_OSM_SERVERS` value
that sends requests somewhere the caller did not name.

Problems in the Overpass servers themselves go to their operators, listed on the
[Overpass API wiki page](https://wiki.openstreetmap.org/wiki/Overpass_API).

## Supported versions

Fixes go to the latest release.
