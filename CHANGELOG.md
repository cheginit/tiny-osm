# Changelog

All notable changes to this project will be documented in this file. The format is based
on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Choose the Overpass servers with `fetch(..., servers=[...])` or the `TINY_OSM_SERVERS`
    environment variable (comma-separated interpreter URLs)

### Fixed

- A mirror that answers HTTP 200 with an HTML error page (its database is down) no
    longer aborts the fetch: the error line is logged and the next mirror is tried
- A mirror that answers HTTP 429 is not queried again for 30 seconds, as the Overpass
    operators require; later queries start with the other mirrors meanwhile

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
