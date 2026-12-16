import hashlib
import io
import json
import os
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import sync_gis_data
import sync_osm_data
from tools import data_bundle


def _make_tar_bytes(entries):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:") as archive:
        for name, content in entries:
            if isinstance(content, tuple) and content[0] == "symlink":
                info = tarfile.TarInfo(name=name)
                info.type = tarfile.SYMTYPE
                info.linkname = content[1]
                archive.addfile(info)
            else:
                raw = content if isinstance(content, bytes) else content.encode("utf-8")
                info = tarfile.TarInfo(name=name)
                info.size = len(raw)
                archive.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


class DataBundleAndSlimmingTests(unittest.TestCase):
    def test_slim_boulder_dataset_strips_unused_properties_and_rounds_coords(self):
        raw_offstreet = {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "geometry": {
                        "type": "LineString",
                        "coordinates": [[-105.2701234567, 40.0151234567], [-105.2699876543, 40.0159876543]],
                    },
                    "properties": {
                        "FACILITYTYPE": "Multi-Use Path",
                        "BICYCLES": "Yes",
                        "EBIKE": "Yes",
                        "OBJECTID": 123,
                        "GLOBALID": "unused-guid",
                        "DETACHMAX": 99,
                    },
                }
            ],
        }
        slim = sync_gis_data.slim_boulder_dataset("boulder_bike_offstreet_data.json", raw_offstreet)
        feat = slim["features"][0]
        self.assertEqual(feat["geometry"]["coordinates"], [[-105.270123, 40.015123], [-105.269988, 40.015988]])
        self.assertEqual(
            feat["properties"],
            {
                "FACILITYTYPE": "Multi-Use Path",
                "BICYCLES": "Yes",
                "EBIKE": "Yes",
                "SOURCE_REGION": "boulder",
                "SOURCE_PRIORITY": sync_gis_data.SOURCE_PRIORITY_CITY,
            },
        )

        raw_playground = {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "geometry": {
                        "type": "Polygon",
                        "coordinates": [[
                            [-105.250123456, 40.010123456],
                            [-105.250223456, 40.010223456],
                            [-105.250123456, 40.010123456],
                        ]],
                    },
                    "properties": {
                        "OBJECTID": 7,
                        "PROPNAME": "North Boulder Park",
                        "NAME": "North Boulder Park Playground",
                        "PLAYTYPE": "Park Playground",
                        "SHAPE_AREA": 1234.56,
                    },
                }
            ],
        }
        slim_pg = sync_gis_data.slim_boulder_dataset("boulder_playground_data.json", raw_playground)
        pg_feat = slim_pg["features"][0]
        self.assertEqual(pg_feat["geometry"]["coordinates"][0][0], [-105.250123, 40.010123])
        self.assertNotIn("SHAPE_AREA", pg_feat["properties"])
        self.assertEqual(pg_feat["properties"]["PROPNAME"], "North Boulder Park")
        self.assertEqual(pg_feat["properties"]["SOURCE_REGION"], "boulder")

    def test_normalize_broomfield_trail_strips_raw_arcgis_properties(self):
        raw = {
            "geometry": {"type": "LineString", "coordinates": [[-105.051234567, 39.951234567], [-105.041234567, 39.961234567]]},
            "properties": {
                "OBJECTID": 42,
                "GlobalID": "{abc}",
                "GIS_ID": "TR-1",
                "STATUS": "EXISTING",
                "BAT_BIKE": "Yes",
                "TRAIL_TYPE": "Multi-Use Path",
                "BAT_SURTYPE": "Concrete",
                "SITE_NAME": "Big Dry Creek Trail",
            },
        }
        normalized = sync_gis_data.normalize_broomfield_trail(raw)
        self.assertIsNotNone(normalized)
        self.assertNotIn("OBJECTID", normalized["properties"])
        self.assertNotIn("GlobalID", normalized["properties"])
        self.assertNotIn("GIS_ID", normalized["properties"])
        self.assertEqual(normalized["properties"]["FACILITYTYPE"], "Multi-Use Path")
        self.assertEqual(normalized["properties"]["NAME"], "Big Dry Creek Trail")
        self.assertEqual(normalized["geometry"]["coordinates"][0], [-105.051235, 39.951235])

    def test_compact_osm_element_rounds_node_coords(self):
        node = sync_osm_data.compact_osm_element({
            "type": "node",
            "id": 123,
            "lat": 40.0151234567,
            "lon": -105.2709876543,
            "user": "ignored",
            "tags": {"highway": "crossing"},
        })
        self.assertEqual(
            node,
            {"type": "node", "id": 123, "lat": 40.015123, "lon": -105.270988, "tags": {"highway": "crossing"}},
        )

    def test_data_bundle_manifest_is_valid_and_complete(self):
        manifest = data_bundle.load_manifest(data_bundle.DEFAULT_MANIFEST_PATH)
        self.assertTrue(manifest["url"].startswith("https://github.com/"))
        self.assertEqual(len(manifest["sha256"]), 64)
        manifest_keys = set(manifest["files"].keys())
        self.assertTrue(set(data_bundle.BUNDLE_FILENAMES).issubset(manifest_keys))
        self.assertTrue(manifest_keys.issubset(set(data_bundle.ALL_BUNDLE_FILENAMES)))
        for filename, digest in manifest["files"].items():
            self.assertEqual(len(digest), 64, f"Bad SHA256 length for {filename}")

    def test_normalize_cotrex_trail_surface_and_bike_flags(self):
        paved = sync_gis_data.normalize_cotrex_trail({
            "id": 101,
            "geometry": {"type": "LineString", "coordinates": [[-105.25123456, 40.01123456], [-105.252, 40.012]]},
            "properties": {
                "name": "Boulder Creek Path",
                "surface": "paved",
                "bike": "yes",
                "manager": "City of Boulder",
                "plowed": "yes",
                "seasonalit": "year-round",
            },
        })
        self.assertIsNotNone(paved)
        self.assertEqual(paved["properties"]["FACILITYTYPE"], "Multi-Use Path")
        self.assertEqual(paved["properties"]["BICYCLES"], "Yes")
        self.assertEqual(paved["properties"]["SOURCE_PRIORITY"], sync_gis_data.SOURCE_PRIORITY_REGIONAL)
        self.assertEqual(paved["properties"]["MANAGER"], "City of Boulder")
        self.assertEqual(paved["properties"]["PLOWED"], "yes")
        self.assertEqual(paved["properties"]["SEASONALITY"], "year-round")

        prohibited = sync_gis_data.normalize_cotrex_trail({
            "id": 102,
            "geometry": {"type": "LineString", "coordinates": [[-105.28, 40.00], [-105.29, 40.00]]},
            "properties": {"name": "Royal Arch Trail", "surface": "dirt", "bike": "no", "manager": "OSMP"},
        })
        self.assertEqual(prohibited["properties"]["FACILITYTYPE"], "Soft Surface Trail")
        self.assertEqual(prohibited["properties"]["BICYCLES"], "No")

    def test_aggregate_drcog_bike_counts_and_corridors(self):
        raw_counts = [
            {
                "geometry": {"type": "Point", "coordinates": [-105.27, 40.015]},
                "properties": {
                    "COUNT_LOC_ID": "001",
                    "NAME": "Boulder Creek",
                    "COUNTY": "Boulder",
                    "COUNT_TYPE": "Bicycle",
                    "COUNT_TOTAL": 400,
                    "HOURS": 24,
                    "YEAR": "2022",
                },
            },
            {
                "geometry": {"type": "Point", "coordinates": [-105.27, 40.015]},
                "properties": {
                    "COUNT_LOC_ID": "001",
                    "NAME": "Boulder Creek",
                    "COUNTY": "Boulder",
                    "COUNT_TYPE": "Bicycle",
                    "COUNT_TOTAL": 600,
                    "HOURS": 24,
                    "YEAR": "2023",
                },
            },
            {
                "geometry": {"type": "Point", "coordinates": [-105.27, 40.015]},
                "properties": {
                    "COUNT_LOC_ID": "001",
                    "NAME": "Boulder Creek",
                    "COUNT_TYPE": "Pedestrian",
                    "COUNT_TOTAL": 9999,
                    "HOURS": 24,
                },
            },
        ]
        agg = sync_gis_data.aggregate_drcog_bike_counts(raw_counts)
        self.assertEqual(len(agg), 1)
        self.assertEqual(agg[0]["properties"]["MEDIAN_DAILY_BIKES"], 500.0)
        self.assertEqual(agg[0]["properties"]["MEAN_DAILY_BIKES"], 500.0)
        self.assertEqual(agg[0]["properties"]["SAMPLE_COUNT"], 2)
        self.assertEqual(agg[0]["properties"]["LATEST_YEAR"], 2023)

    def test_osm_bike_route_relation_propagation(self):
        elements = [
            {"type": "node", "id": 1, "lat": 40.01, "lon": -105.27},
            {"type": "node", "id": 2, "lat": 40.02, "lon": -105.27},
            {"type": "way", "id": 500, "nodes": [1, 2], "tags": {"highway": "cycleway", "name": "US 36 Path"}},
            {
                "type": "relation",
                "id": 99,
                "members": [{"type": "way", "ref": 500, "role": ""}],
                "tags": {"type": "route", "route": "bicycle", "network": "rcn", "name": "US 36 Bikeway", "ref": "B36"},
            },
        ]
        merged = sync_osm_data.merge_and_dedupe_elements([elements])
        ways = [el for el in merged if el["type"] == "way"]
        self.assertEqual(len(ways), 1)
        self.assertEqual(ways[0]["tags"]["bike_route_network"], "rcn")
        self.assertEqual(ways[0]["tags"]["bike_route_name"], "US 36 Bikeway")
        self.assertEqual(ways[0]["tags"]["bike_route_ref"], "B36")

    def test_elevation_grid_round_trip_and_grade_smoothing(self):
        from array import array
        from elevation_grid import (
            ElevationGrid,
            compute_grade_modifier,
            compute_smoothed_edge_grade,
            quantize_elevation_m,
        )

        # 2x2 grid: SW=1600m, SE=1620m, NW=1640m, NE=1660m
        q = array("H", [
            quantize_elevation_m(1600.0),
            quantize_elevation_m(1620.0),
            quantize_elevation_m(1640.0),
            quantize_elevation_m(1660.0),
        ])
        grid = ElevationGrid(2, 2, 40.0, -105.3, 0.01, 0.01, 1000.0, 0.1, q)
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "test_elev.bin")
            grid.save(path)
            loaded = ElevationGrid.load(path)
            self.assertIsNotNone(loaded)
            self.assertAlmostEqual(loaded.sample(40.005, -105.295), 1630.0, places=2)
            self.assertIsNone(loaded.sample(39.0, -105.0))

        # Short edge (<15m) should smooth grade over 15m run
        grade_short, gain_short = compute_smoothed_edge_grade(1600.0, 1601.5, 5.0)
        self.assertAlmostEqual(grade_short, 10.0, places=2)
        self.assertAlmostEqual(gain_short, 1.5, places=2)
        # Flat/downhill has 1.0 modifier; steep uphill >6% has penalty
        self.assertEqual(compute_grade_modifier(2.5, 1.0), 1.0)
        self.assertEqual(compute_grade_modifier(-5.0, 1.0), 1.0)
        self.assertGreater(compute_grade_modifier(7.5, 1.0), 1.5)

    def test_extract_and_verify_tar_round_trip_and_security_rejections(self):
        sample_a = b'{"elements":[]}'
        sample_b = b'{"type":"FeatureCollection","features":[]}'
        expected = {
            "a.json": hashlib.sha256(sample_a).hexdigest(),
            "b.json": hashlib.sha256(sample_b).hexdigest(),
        }

        with tempfile.TemporaryDirectory() as tmpdir:
            # Valid extraction
            tar_path = os.path.join(tmpdir, "valid.tar")
            with open(tar_path, "wb") as f:
                f.write(_make_tar_bytes([("a.json", sample_a), ("b.json", sample_b)]))
            dest = os.path.join(tmpdir, "out")
            data_bundle.extract_and_verify_tar(tar_path, dest, expected)
            ok, mismatches = data_bundle.verify_directory(dest, {"files": expected})
            self.assertTrue(ok)
            self.assertEqual(mismatches, [])

            # Tampered content rejected
            bad_hash_tar = os.path.join(tmpdir, "tampered.tar")
            with open(bad_hash_tar, "wb") as f:
                f.write(_make_tar_bytes([("a.json", b'{"tampered":true}'), ("b.json", sample_b)]))
            with self.assertRaisesRegex(ValueError, "SHA256 mismatch"):
                data_bundle.extract_and_verify_tar(bad_hash_tar, os.path.join(tmpdir, "out_tampered"), expected)

            # Traversal path rejected
            traversal_tar = os.path.join(tmpdir, "traversal.tar")
            with open(traversal_tar, "wb") as f:
                f.write(_make_tar_bytes([("../a.json", sample_a), ("b.json", sample_b)]))
            with self.assertRaisesRegex(ValueError, "traversal"):
                data_bundle.extract_and_verify_tar(traversal_tar, os.path.join(tmpdir, "out_trav"), expected)

            # Symlink rejected
            symlink_tar = os.path.join(tmpdir, "symlink.tar")
            with open(symlink_tar, "wb") as f:
                f.write(_make_tar_bytes([("a.json", ("symlink", "/etc/passwd")), ("b.json", sample_b)]))
            with self.assertRaisesRegex(ValueError, "non-regular"):
                data_bundle.extract_and_verify_tar(symlink_tar, os.path.join(tmpdir, "out_sym"), expected)

            # Missing expected file rejected
            missing_tar = os.path.join(tmpdir, "missing.tar")
            with open(missing_tar, "wb") as f:
                f.write(_make_tar_bytes([("a.json", sample_a)]))
            with self.assertRaisesRegex(ValueError, "missing expected files"):
                data_bundle.extract_and_verify_tar(missing_tar, os.path.join(tmpdir, "out_miss"), expected)

    def test_fetch_skips_download_when_local_files_already_match(self):
        sample = b'{"ok":true}'
        expected_sha = hashlib.sha256(sample).hexdigest()
        with tempfile.TemporaryDirectory() as tmpdir:
            data_path = os.path.join(tmpdir, "a.json")
            with open(data_path, "wb") as f:
                f.write(sample)
            manifest_path = os.path.join(tmpdir, "data_bundle.json")
            with open(manifest_path, "w", encoding="utf-8") as f:
                json.dump({
                    "tag": "front-range-data-test",
                    "asset": "front-range-data-test.tar.zst",
                    "url": "https://example.com/front-range-data-test.tar.zst",
                    "sha256": "0" * 64,
                    "files": {"a.json": expected_sha},
                }, f)

            with patch.object(data_bundle, "download_file", side_effect=AssertionError("should not download")):
                rc = data_bundle.main(["fetch", "--manifest", manifest_path, "--dest", tmpdir])
            self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
