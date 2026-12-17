`fetch(..., source="overturemaps")` reads `OSMFilters.HIGHWAY`, `OSMFilters.WATER_BODY`,
and `OSMFilters.WATERWAY` from the public GeoParquet release of Overture Maps, which is
built from OSM, with no Overpass query. It needs the new `overturemaps` extra
(`pip install "tiny-osm[overturemaps]"`), reads the latest release unless `release` pins
one, and raises the new `tiny_osm.OvertureError` when a release cannot be read.
