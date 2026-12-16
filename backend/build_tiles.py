#!/usr/bin/env python3
"""Export unsimplified official bike-routes GeoJSON and compile backend/bike-routes.pmtiles via tippecanoe."""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile

BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

DEFAULT_OUTPUT_PATH = os.path.join(BACKEND_DIR, "bike-routes.pmtiles")
DEFAULT_LAYER_NAME = "bike_routes"
DEFAULT_MIN_ZOOM = 8
DEFAULT_MAX_ZOOM = 15


def export_bike_routes_geojson(region_id=None, output_path=None):
    """Build unsimplified official bike-routes GeoJSON using backend/app.py."""
    from app import UNIFIED_GRAPH_ID, build_bike_routes_geojson

    target_region = region_id or UNIFIED_GRAPH_ID
    geojson = build_bike_routes_geojson(target_region, simplify=False, store=False)
    if output_path:
        with open(output_path, "w", encoding="utf-8") as handle:
            json.dump(geojson, handle, separators=(",", ":"))
    return geojson


def compile_geojson_to_pmtiles(
    geojson_path,
    output_path=DEFAULT_OUTPUT_PATH,
    layer_name=DEFAULT_LAYER_NAME,
    min_zoom=DEFAULT_MIN_ZOOM,
    max_zoom=DEFAULT_MAX_ZOOM,
):
    """Compile a GeoJSON FeatureCollection into a PMTiles v3 archive via tippecanoe."""
    tippecanoe_bin = shutil.which("tippecanoe")
    if not tippecanoe_bin:
        raise RuntimeError(
            "`tippecanoe` CLI is required to build bike-routes.pmtiles "
            "(install via `brew install tippecanoe`)."
        )

    output_path = os.path.abspath(output_path)
    out_dir = os.path.dirname(output_path)
    os.makedirs(out_dir, exist_ok=True)

    fd, tmp_path = tempfile.mkstemp(prefix=".bike-routes.", suffix=".pmtiles", dir=out_dir)
    os.close(fd)
    try:
        cmd = [
            tippecanoe_bin,
            "--force",
            "-o",
            tmp_path,
            f"-Z{int(min_zoom)}",
            f"-z{int(max_zoom)}",
            f"--layer={layer_name}",
            "--name=Colorado Bike Map Official Bike Routes",
            "--description=Official Front Range bike paths, protected lanes, bike lanes, and designated bike routes",
            "--coalesce-densest-as-needed",
            "--extend-zooms-if-still-dropping",
            geojson_path,
        ]
        subprocess.run(cmd, check=True)
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, output_path)
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise

    size_kb = os.path.getsize(output_path) / 1024.0
    print(f"Built {output_path} ({size_kb:.1f} KiB, z{min_zoom}-z{max_zoom}, layer={layer_name})")
    return output_path


def build_bike_routes_tiles(
    output_path=DEFAULT_OUTPUT_PATH,
    region_id=None,
    geojson_path=None,
    min_zoom=DEFAULT_MIN_ZOOM,
    max_zoom=DEFAULT_MAX_ZOOM,
):
    """Export unsimplified bike routes (unless geojson_path is given) and compile to PMTiles."""
    if geojson_path:
        return compile_geojson_to_pmtiles(
            geojson_path,
            output_path=output_path,
            min_zoom=min_zoom,
            max_zoom=max_zoom,
        )

    with tempfile.TemporaryDirectory(prefix="bike-routes-tiles-") as tmpdir:
        exported_path = os.path.join(tmpdir, "bike_routes.geojson")
        geojson = export_bike_routes_geojson(region_id=region_id, output_path=exported_path)
        feature_count = len(geojson.get("features") or [])
        if feature_count == 0:
            raise RuntimeError("No official bike route features available to compile into PMTiles.")
        print(f"Exported {feature_count} full-detail bike route features for tippecanoe.")
        return compile_geojson_to_pmtiles(
            exported_path,
            output_path=output_path,
            min_zoom=min_zoom,
            max_zoom=max_zoom,
        )


def main(argv=None):
    parser = argparse.ArgumentParser(description="Build backend/bike-routes.pmtiles from official bike routes.")
    parser.add_argument("--output", default=DEFAULT_OUTPUT_PATH, help="Output PMTiles path")
    parser.add_argument("--region", default=None, help="Region ID (defaults to unified front_range)")
    parser.add_argument("--geojson", default=None, help="Optional pre-exported GeoJSON path to compile")
    parser.add_argument("--export-geojson", default=None, help="Export GeoJSON to this path and exit without running tippecanoe")
    parser.add_argument("--min-zoom", type=int, default=DEFAULT_MIN_ZOOM)
    parser.add_argument("--max-zoom", type=int, default=DEFAULT_MAX_ZOOM)
    args = parser.parse_args(argv)

    if args.export_geojson:
        geojson = export_bike_routes_geojson(region_id=args.region, output_path=args.export_geojson)
        print(f"Exported {len(geojson.get('features') or [])} features to {args.export_geojson}")
        return 0

    build_bike_routes_tiles(
        output_path=args.output,
        region_id=args.region,
        geojson_path=args.geojson,
        min_zoom=args.min_zoom,
        max_zoom=args.max_zoom,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
