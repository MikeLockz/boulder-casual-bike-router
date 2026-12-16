import gzip
import json
import os
import struct
import tempfile
import unittest
from unittest.mock import patch

import app as router
import build_tiles
import map_tiles
from pmtiles_reader import (
    COMPRESSION_GZIP,
    COMPRESSION_NONE,
    PMTILES_MAGIC,
    PMTILES_SPEC_VERSION,
    TILE_TYPE_MVT,
    PMTilesReader,
    zxy_to_tileid,
)


def _encode_varint(value):
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            break
    return bytes(out)


def _encode_directory(entries):
    """Encode list of (tile_id, offset, length, run_length) in PMTiles v3 directory format."""
    buf = bytearray()
    buf.extend(_encode_varint(len(entries)))
    last_id = 0
    for tile_id, _, _, _ in entries:
        buf.extend(_encode_varint(tile_id - last_id))
        last_id = tile_id
    for _, _, _, run_length in entries:
        buf.extend(_encode_varint(run_length))
    for _, _, length, _ in entries:
        buf.extend(_encode_varint(length))
    for idx, (_, offset, _, _) in enumerate(entries):
        if idx > 0 and offset == entries[idx - 1][1] + entries[idx - 1][2]:
            buf.extend(_encode_varint(0))
        else:
            buf.extend(_encode_varint(offset + 1))
    return bytes(buf)


def _write_synthetic_pmtiles(path, tiles_by_zxy, use_leaf=False, tile_compression=COMPRESSION_GZIP):
    """Write a valid minimal PMTiles v3 archive for unit tests."""
    sorted_items = sorted(
        ((zxy_to_tileid(z, x, y), payload) for (z, x, y), payload in tiles_by_zxy.items()),
        key=lambda item: item[0],
    )
    tile_data = bytearray()
    leaf_entries = []
    for tile_id, raw_payload in sorted_items:
        encoded_payload = (
            gzip.compress(raw_payload) if tile_compression == COMPRESSION_GZIP else raw_payload
        )
        offset = len(tile_data)
        tile_data.extend(encoded_payload)
        leaf_entries.append((tile_id, offset, len(encoded_payload), 1))

    metadata_bytes = gzip.compress(
        json.dumps(
            {
                "name": "Test Bike Routes",
                "vector_layers": [
                    {
                        "id": "bike_routes",
                        "minzoom": 8,
                        "maxzoom": 14,
                        "fields": {
                            "route_category": "String",
                            "FACILITYTYPE": "String",
                            "name": "String",
                        },
                    }
                ],
            }
        ).encode("utf-8")
    )

    if use_leaf and leaf_entries:
        leaf_dir_bytes = gzip.compress(_encode_directory(leaf_entries))
        root_dir_bytes = gzip.compress(
            _encode_directory([(leaf_entries[0][0], 0, len(leaf_dir_bytes), 0)])
        )
    else:
        leaf_dir_bytes = b""
        root_dir_bytes = gzip.compress(_encode_directory(leaf_entries))

    root_dir_offset = 127
    metadata_offset = root_dir_offset + len(root_dir_bytes)
    leaf_dirs_offset = metadata_offset + len(metadata_bytes)
    tile_data_offset = leaf_dirs_offset + len(leaf_dir_bytes)

    header = bytearray()
    header.extend(PMTILES_MAGIC)
    header.append(PMTILES_SPEC_VERSION)
    header.extend(
        struct.pack(
            "<11Q6B4iB2i",
            root_dir_offset,
            len(root_dir_bytes),
            metadata_offset,
            len(metadata_bytes),
            leaf_dirs_offset,
            len(leaf_dir_bytes),
            tile_data_offset,
            len(tile_data),
            len(leaf_entries),
            len(leaf_entries),
            len(leaf_entries),
            1,  # clustered
            COMPRESSION_GZIP,
            tile_compression,
            TILE_TYPE_MVT,
            8,  # min_zoom
            14,  # max_zoom
            int(-105.30 * 1e7),
            int(39.85 * 1e7),
            int(-104.98 * 1e7),
            int(40.105 * 1e7),
            12,
            int(-105.16 * 1e7),
            int(39.98 * 1e7),
        )
    )
    assert len(header) == 127

    with open(path, "wb") as handle:
        handle.write(header)
        handle.write(root_dir_bytes)
        handle.write(metadata_bytes)
        handle.write(leaf_dir_bytes)
        handle.write(tile_data)


class PMTilesReaderTests(unittest.TestCase):
    def test_hilbert_zxy_to_tileid_reference_values(self):
        self.assertEqual(zxy_to_tileid(0, 0, 0), 0)
        self.assertEqual(zxy_to_tileid(1, 0, 0), 1)
        self.assertEqual(zxy_to_tileid(1, 0, 1), 2)
        self.assertEqual(zxy_to_tileid(1, 1, 1), 3)
        self.assertEqual(zxy_to_tileid(1, 1, 0), 4)
        self.assertEqual(zxy_to_tileid(2, 0, 0), 5)
        with self.assertRaises(ValueError):
            zxy_to_tileid(1, 2, 0)
        with self.assertRaises(ValueError):
            zxy_to_tileid(-1, 0, 0)

    def test_read_synthetic_root_and_leaf_directories(self):
        sample_tiles = {
            (8, 53, 97): b"fake-mvt-z8-boulder",
            (12, 850, 1551): b"fake-mvt-z12-boulder",
            (14, 3401, 6200): b"fake-mvt-z14-boulder",
        }
        for use_leaf in (False, True):
            for compression in (COMPRESSION_GZIP, COMPRESSION_NONE):
                with tempfile.TemporaryDirectory() as tmpdir:
                    pm_path = os.path.join(tmpdir, "test.pmtiles")
                    _write_synthetic_pmtiles(
                        pm_path, sample_tiles, use_leaf=use_leaf, tile_compression=compression
                    )
                    with PMTilesReader(pm_path) as reader:
                        self.assertEqual(reader.header.spec_version, 3)
                        self.assertEqual(reader.header.min_zoom, 8)
                        self.assertEqual(reader.header.max_zoom, 14)
                        self.assertEqual(reader.metadata["name"], "Test Bike Routes")
                        for (z, x, y), expected in sample_tiles.items():
                            gz = reader.get_tile_gzipped(z, x, y)
                            self.assertIsNotNone(gz)
                            self.assertEqual(gzip.decompress(gz), expected)
                        self.assertIsNone(reader.get_tile_gzipped(14, 0, 0))


class MapTilesEndpointTests(unittest.TestCase):
    def setUp(self):
        self.client = router.app.test_client()
        self._tmpdir = tempfile.TemporaryDirectory()
        self.pmtiles_path = os.path.join(self._tmpdir.name, "bike-routes.pmtiles")
        _write_synthetic_pmtiles(
            self.pmtiles_path,
            {
                (12, 850, 1551): b"mvt-boulder-payload",
                (14, 3401, 6200): b"mvt-boulder-z14-payload",
            },
        )
        self._orig_store = map_tiles._default_tile_store
        map_tiles.set_tile_store_path(self.pmtiles_path)
        _, self.version = map_tiles.get_tile_store().get_reader_and_version()
        self.assertTrue(self.version.startswith("br-"))

    def tearDown(self):
        map_tiles._default_tile_store.close()
        map_tiles._default_tile_store = self._orig_store
        self._tmpdir.cleanup()

    def test_tile_200_304_204_404_and_immutable_headers(self):
        resp = self.client.get(f"/tiles/{self.version}/bike-routes/12/850/1551.pbf")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get("Content-Type"), "application/vnd.mapbox-vector-tile")
        self.assertEqual(resp.headers.get("Content-Encoding"), "gzip")
        self.assertEqual(
            resp.headers.get("Cache-Control"), "public, max-age=31536000, immutable"
        )
        etag = resp.headers.get("ETag")
        self.assertTrue(etag)
        self.assertEqual(gzip.decompress(resp.data), b"mvt-boulder-payload")

        # Conditional 304
        resp_304 = self.client.get(
            f"/tiles/{self.version}/bike-routes/12/850/1551.pbf",
            headers={"If-None-Match": etag},
        )
        self.assertEqual(resp_304.status_code, 304)
        self.assertEqual(resp_304.headers.get("ETag"), etag)

        # Empty tile -> 204
        resp_204 = self.client.get(f"/tiles/{self.version}/bike-routes/12/0/0.pbf")
        self.assertEqual(resp_204.status_code, 204)
        self.assertEqual(
            resp_204.headers.get("Cache-Control"), "public, max-age=31536000, immutable"
        )

        # Wrong version -> 404
        resp_bad_ver = self.client.get("/tiles/br-deadbeef00/bike-routes/12/850/1551.pbf")
        self.assertEqual(resp_bad_ver.status_code, 404)

        # Out of bounds coords -> 404
        resp_oob = self.client.get(f"/tiles/{self.version}/bike-routes/12/99999/0.pbf")
        self.assertEqual(resp_oob.status_code, 404)

    def test_tilejson_uses_dynamic_forwarded_origin(self):
        resp = self.client.get(
            f"/tiles/{self.version}/bike-routes/tilejson.json",
            headers={"Host": "bike.lockdev.com", "X-Forwarded-Proto": "https"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            resp.headers.get("Cache-Control"), "public, max-age=31536000, immutable"
        )
        data = resp.get_json()
        self.assertEqual(data["tilejson"], "3.0.0")
        self.assertEqual(data["minzoom"], 8)
        self.assertEqual(data["maxzoom"], 14)
        self.assertEqual(
            data["tiles"],
            [f"https://bike.lockdev.com/tiles/{self.version}/bike-routes/{{z}}/{{x}}/{{y}}.pbf"],
        )

    def test_missing_pmtiles_returns_503_without_crashing(self):
        missing_path = os.path.join(self._tmpdir.name, "does-not-exist.pmtiles")
        map_tiles.set_tile_store_path(missing_path)

        resp_tile = self.client.get("/tiles/br-0000000000/bike-routes/12/850/1551.pbf")
        self.assertEqual(resp_tile.status_code, 503)

        resp_tj = self.client.get("/tiles/br-0000000000/bike-routes/tilejson.json")
        self.assertEqual(resp_tj.status_code, 503)

        # Styles still render gracefully with fallback unavailable version
        resp_style = self.client.get("/map-styles/dark.json")
        self.assertEqual(resp_style.status_code, 200)

    def test_styles_dark_and_daylight_schema_and_layer_ordering(self):
        expected_minzooms = {
            "bike-routes-featured-halo": 8,
            "bike-routes-featured": 8,
            "bike-routes-featured-labels": 10,
            "bike-routes-paths": 10,
            "bike-routes-protected": 10,
            "bike-routes-lanes": 10,
            "bike-routes-sidepaths": 10,
            "bike-routes-designated": 12,
            "bike-routes-soft-trails": 12,
            "bike-routes-labels": 12,
            "bike-routes-lanes-casing": 13,
            "bike-routes-connectors": 15,
        }
        expected_fixed_colors_by_theme = {
            "dark": {
                "bike-routes-protected": "#38bdf8",
                "bike-routes-connectors": "#94a3b8",
            },
            "daylight": {
                "bike-routes-protected": "#0284c7",
                "bike-routes-connectors": "#475569",
            },
        }
        tier_driven_layers = {
            "bike-routes-paths",
            "bike-routes-lanes",
            "bike-routes-sidepaths",
            "bike-routes-soft-trails",
            "bike-routes-designated",
        }
        for theme, expected_colors in expected_fixed_colors_by_theme.items():
            resp = self.client.get(
                f"/map-styles/{theme}.json",
                headers={"Host": "localhost:8081", "X-Forwarded-Proto": "http"},
            )
            self.assertEqual(resp.status_code, 200)
            style = resp.get_json()
            self.assertEqual(style["version"], 8)
            self.assertEqual(set(style["sources"].keys()), {"openmaptiles", "bike-routes"})
            self.assertEqual(
                style["sources"]["openmaptiles"]["url"],
                "https://tiles.openfreemap.org/planet",
            )
            self.assertEqual(
                style["sources"]["bike-routes"]["url"],
                f"http://localhost:8081/tiles/{self.version}/bike-routes/tilejson.json",
            )
            self.assertTrue(style["glyphs"].startswith("https://"))
            self.assertTrue(style["sprite"].startswith("https://"))

            # Verify 100% vector (no raster sources)
            for src in style["sources"].values():
                self.assertEqual(src["type"], "vector")

            layers = style["layers"]
            layer_ids = [l["id"] for l in layers]
            bike_indices = []
            for lid in map_tiles.BIKE_ROUTES_LAYER_IDS:
                self.assertIn(lid, layer_ids)
                idx = layer_ids.index(lid)
                bike_indices.append(idx)
                layer = layers[idx]
                self.assertEqual(layer["source"], "bike-routes")
                self.assertEqual(layer["source-layer"], "bike_routes")
                self.assertEqual(layer.get("minzoom"), expected_minzooms[lid], f"{theme}:{lid}")
                if lid in expected_colors:
                    self.assertEqual(layer["paint"]["line-color"], expected_colors[lid])
                if lid in tier_driven_layers:
                    self.assertIsInstance(layer["paint"]["line-color"], list)
                    self.assertEqual(layer["paint"]["line-color"][0], "match")
                    self.assertIsInstance(layer["paint"]["line-width"], list)
                    self.assertEqual(layer["paint"]["line-width"][0], "interpolate")

            # Verify bike line layers are above roads and below street/place labels,
            # while bike symbol labels sit above road names (for collision priority) and below place labels.
            road_idx = max(
                i
                for i, l in enumerate(layers)
                if l.get("source-layer") == "transportation" and l.get("type") == "line"
            )
            street_label_indices = [
                i
                for i, l in enumerate(layers)
                if l.get("source-layer") == "transportation_name"
                and l.get("type") == "symbol"
            ]
            road_name_indices = [
                i
                for i in street_label_indices
                if "shield" not in str(layers[i].get("id") or "")
            ]
            place_label_indices = [
                i
                for i, l in enumerate(layers)
                if l.get("source-layer") == "place"
                and l.get("type") == "symbol"
            ]
            bike_line_indices = [i for i in bike_indices if layers[i].get("type") == "line"]
            bike_label_indices = [i for i in bike_indices if layers[i].get("type") == "symbol"]

            self.assertGreater(min(bike_line_indices), road_idx)
            self.assertLess(max(bike_line_indices), min(street_label_indices))
            self.assertGreater(min(bike_label_indices), max(road_name_indices))
            self.assertLess(max(bike_label_indices), min(place_label_indices))
            self.assertGreater(
                layer_ids.index("bike-routes-featured-labels"),
                layer_ids.index("bike-routes-labels"),
            )

            # Verify basemap path labels are suppressed and road/trail labels share unified halos
            if theme == "dark":
                road_name = layers[layer_ids.index("highway_name_other")]
                self.assertIn(["!=", ["get", "class"], "path"], road_name.get("filter") or [])
                self.assertNotIn("text-transform", road_name.get("layout") or {})
                self.assertEqual(road_name["paint"]["text-halo-width"], 1.9)
            else:
                path_name = layers[layer_ids.index("highway-name-path")]
                self.assertEqual((path_name.get("layout") or {}).get("visibility"), "none")
                minor_name = layers[layer_ids.index("highway-name-minor")]
                self.assertEqual(minor_name["paint"]["text-halo-width"], 1.9)

            featured_lbl = layers[layer_ids.index("bike-routes-featured-labels")]
            self.assertEqual(featured_lbl["layout"]["text-font"], ["Noto Sans Bold"])
            self.assertEqual(featured_lbl["paint"]["text-halo-width"], 1.9)

        # Unknown theme -> 404
        resp_404 = self.client.get("/map-styles/satellite.json")
        self.assertEqual(resp_404.status_code, 404)

    def test_bike_tier_classification_and_tippecanoe_minzoom(self):
        # Tier 1: Featured regional spine / loops + OSM rcn
        self.assertEqual(
            router.classify_bike_route_tier("paths", "paved", featured_route="us36_bikeway"),
            1,
        )
        self.assertEqual(
            router.classify_bike_route_tier("paths", "paved", osm_network="rcn"),
            1,
        )
        # Neighborhood HOA network trails & access spurs must not match featured spine specs
        self.assertIsNone(router.match_featured_bike_route("Rock Creek Network Trail"))
        self.assertIsNone(router.match_featured_bike_route("Big Dry Creek Park Trail"))
        self.assertIsNone(router.match_featured_bike_route("US-36 Bikeway Trail Access"))
        self.assertIsNotNone(router.match_featured_bike_route("Rock Creek Trail"))
        # Tier 2: Protected lanes, DRCOG ATC corridors, OSM lcn bikeways, high daily bike counts, wide named paths
        self.assertEqual(router.classify_bike_route_tier("protected"), 2)
        self.assertEqual(router.classify_bike_route_tier("paths", "paved", is_atc=True), 2)
        self.assertEqual(router.classify_bike_route_tier("paths", "paved", osm_network="lcn"), 2)
        self.assertEqual(router.classify_bike_route_tier("lanes", daily_bikes=220.0), 2)
        self.assertEqual(
            router.classify_bike_route_tier("paths", "paved", label_name="Broad Path", width_ft=10.0),
            2,
        )
        # Tier 3: Named paved paths, sidepaths, standard bike lanes, ATC soft/designated
        self.assertEqual(
            router.classify_bike_route_tier("paths", "paved", label_name="Park Trail"),
            3,
        )
        self.assertEqual(router.classify_bike_route_tier("paths", "sidepath"), 3)
        self.assertEqual(router.classify_bike_route_tier("lanes"), 3)
        self.assertEqual(router.classify_bike_route_tier("paths", "soft", is_atc=True), 3)
        self.assertEqual(router.classify_bike_route_tier("designated", daily_bikes=90.0), 3)
        # Tier 4: Unnamed local paved paths, local soft trails, local designated streets, demoted spurs
        self.assertEqual(router.classify_bike_route_tier("paths", "paved"), 4)
        self.assertEqual(router.classify_bike_route_tier("paths", "soft"), 4)
        self.assertEqual(router.classify_bike_route_tier("designated"), 4)
        self.assertEqual(
            router.classify_bike_route_tier("paths", "paved", is_atc=True, osm_network="lcn", is_spur=True),
            4,
        )
        # Tier 5: Crosswalk connectors
        self.assertEqual(router.classify_bike_route_tier("connectors", "crosswalk"), 5)

        # Topological spur pruner: prunes a 55m side-spur off a primary trail while keeping main stem & road crossing
        main_west = {
            "featured_route": "se_community_loop",
            "category": "paths",
            "line": [[-105.0700, 39.9200], [-105.0660, 39.9200]],  # ~340m west segment
        }
        main_east = {
            "featured_route": "se_community_loop",
            "category": "paths",
            "line": [[-105.0657, 39.9200], [-105.0610, 39.9200]],  # ~400m east segment across 25m road gap
        }
        short_spur = {
            "featured_route": "se_community_loop",
            "category": "paths",
            "line": [[-105.0680, 39.9200], [-105.0680, 39.9205]],  # ~55m perpendicular dead-end stub
        }
        spurs = router._identify_featured_route_spurs([main_west, main_east, short_spur])
        self.assertEqual(spurs, {2})

        sample_fc = {
            "type": "FeatureCollection",
            "features": [
                {"type": "Feature", "properties": {"bike_tier": tier}, "geometry": None}
                for tier in (1, 2, 3, 4, 5)
            ],
        }
        build_tiles.attach_tippecanoe_zooms(sample_fc, layer_name="bike_routes", min_zoom=8)
        zooms = [f["tippecanoe"]["minzoom"] for f in sample_fc["features"]]
        self.assertEqual(zooms, [8, 10, 12, 13, 15])

    def test_basemap_tilejson_url_env_override(self):
        custom_url = "https://tiles.lockdev.com/basemap/tilejson.json"
        with patch.dict(os.environ, {"BASEMAP_TILEJSON_URL": custom_url}):
            resp = self.client.get(
                "/map-styles/dark.json",
                headers={"Host": "bike.lockdev.com", "X-Forwarded-Proto": "https"},
            )
            self.assertEqual(resp.status_code, 200)
            style = resp.get_json()
            self.assertEqual(style["sources"]["openmaptiles"]["url"], custom_url)

    def test_api_config_exposes_map_styles_and_tile_versions(self):
        resp = self.client.get(
            "/api/config",
            headers={"Host": "localhost:8081", "X-Forwarded-Proto": "http"},
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertIn("map_styles", data)
        self.assertIn("tile_versions", data)
        self.assertEqual(data["map_styles"]["default"], "dark")
        theme_ids = [t["id"] for t in data["map_styles"]["themes"]]
        self.assertEqual(theme_ids, ["dark", "daylight"])
        self.assertEqual(
            data["map_styles"]["themes"][0]["url"],
            "http://localhost:8081/map-styles/dark.json",
        )
        self.assertEqual(data["tile_versions"]["bike_routes"], self.version)
        self.assertTrue(data["tile_versions"]["bike_routes_available"])

    def test_merge_bike_route_labels(self):
        self.assertEqual(
            router._merge_bike_route_labels("Broomfield Trail", "Community Ditch Trail"),
            "Broomfield Trail / Community Ditch Trail",
        )
        self.assertEqual(
            router._merge_bike_route_labels("Foothills Pkwy Path", "Foothills Parkway Multi-Use Path"),
            "Foothills Pkwy Path",
        )
        self.assertEqual(
            router._merge_bike_route_labels("Fourmile Creek Path", "Four Mile Creek Path"),
            "Fourmile Creek Path",
        )
        self.assertEqual(
            router._merge_bike_route_labels("EBCP - Multi-Use Path", "East Boulder Community Park path"),
            "EBCP - Multi-Use Path",
        )
        self.assertEqual(
            router._merge_bike_route_labels("Southeast Community Loop", "Country Vista Park"),
            "Southeast Community Loop",
        )
        self.assertEqual(
            router._merge_bike_route_labels("Civic Park Multi-Use Path", "Boulder Creek Path"),
            "Boulder Creek Path / Civic Park Multi-Use Path",
        )


if __name__ == "__main__":
    unittest.main()
