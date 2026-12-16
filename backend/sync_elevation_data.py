#!/usr/bin/env python3
"""Sync USGS 3DEP 1/3 arc-second (~10m) elevation data into a compact binary grid.

Queries the USGS TNM API for GeoTIFF tiles covering `UNIFIED_SERVICE_BBOX`,
reads only the intersecting bbox windows directly via rasterio `/vsicurl/`
(avoiding committing or keeping ~375 MB raw GeoTIFFs), resamples onto a
uniform ~20m quantized grid, writes `backend/front_range_elevation_grid.bin`,
and invalidates the unified graph cache.
"""

import argparse
from array import array
import json
import math
import os
import re
import sys
import tempfile
import urllib.parse
import urllib.request

BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from elevation_grid import (
    ELEVATION_NODATA_U16,
    ElevationGrid,
    quantize_elevation_m,
)
from graph_cache import UNIFIED_GRAPH_ID, UNIFIED_SERVICE_BBOX, invalidate_graph_cache

TNM_PRODUCTS_URL = "https://tnmaccess.nationalmap.gov/api/v1/products"
TNM_DATASET_NAME = "National Elevation Dataset (NED) 1/3 arc-second"
ELEVATION_GRID_FILENAME = "front_range_elevation_grid.bin"

# Slightly padded around UNIFIED_SERVICE_BBOX = (39.85, -105.30, 40.105, -104.98)
DEFAULT_GRID_PADDING_DEG = 0.005
DEFAULT_DLAT = 0.00018   # ~20.0 m
DEFAULT_DLON = 0.000225  # ~19.2 m at 40N
DEFAULT_BASE_ELEV_M = 1000.0
DEFAULT_SCALE_M = 0.1

_TILE_CELL_RE = re.compile(r"([ns]\d{2}[ew]\d{3})", re.IGNORECASE)
_TILE_DATE_RE = re.compile(r"(20\d{6})")


def query_tnm_3dep_tiles(bbox=UNIFIED_SERVICE_BBOX):
    """Query USGS TNM API and select the newest GeoTIFF download URL per 1x1 deg cell."""
    south, west, north, east = bbox
    params = {
        "datasets": TNM_DATASET_NAME,
        "prodFormats": "GeoTIFF",
        "bbox": f"{west},{south},{east},{north}",
        "max": 100,
    }
    url = f"{TNM_PRODUCTS_URL}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"User-Agent": "ColoradoBikeMap/1.0 (ElevationSync)"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        payload = json.loads(resp.read().decode("utf-8"))

    items = payload.get("items") or []
    best_by_cell = {}
    for item in items:
        dl_url = str(item.get("downloadURL") or "").strip()
        if not dl_url.lower().endswith(".tif"):
            continue
        title = str(item.get("title") or dl_url)
        cell_match = _TILE_CELL_RE.search(title) or _TILE_CELL_RE.search(dl_url)
        cell_key = cell_match.group(1).lower() if cell_match else dl_url
        date_match = _TILE_DATE_RE.search(title) or _TILE_DATE_RE.search(dl_url)
        date_key = date_match.group(1) if date_match else "00000000"
        is_current = "/current/" in dl_url
        rank = (1 if is_current else 0, date_key, dl_url)
        prev = best_by_cell.get(cell_key)
        if prev is None or rank > prev[0]:
            best_by_cell[cell_key] = (rank, {
                "cell": cell_key,
                "title": title,
                "url": dl_url,
                "date": date_key,
                "size_bytes": item.get("sizeInBytes"),
            })

    selected = [entry[1] for _, entry in sorted(best_by_cell.items())]
    if not selected:
        raise RuntimeError(f"USGS TNM API returned no GeoTIFF tiles for bbox {bbox}")
    return selected


def _open_raster_window(url, west, south, east, north, allow_download_fallback=True):
    import numpy as np
    import rasterio
    from rasterio.windows import from_bounds, Window

    def _read_from_ds(src):
        # Intersect requested bounds with tile bounds
        ib_west = max(west, src.bounds.left)
        ib_south = max(south, src.bounds.bottom)
        ib_east = min(east, src.bounds.right)
        ib_north = min(north, src.bounds.top)
        if ib_west >= ib_east or ib_south >= ib_north:
            return None
        win = from_bounds(ib_west, ib_south, ib_east, ib_north, src.transform)
        # Pad by 2 pixels on each side so bilinear interpolation near tile edges stays clean
        col_off = max(0, int(math.floor(win.col_off)) - 2)
        row_off = max(0, int(math.floor(win.row_off)) - 2)
        col_end = min(src.width, int(math.ceil(win.col_off + win.width)) + 2)
        row_end = min(src.height, int(math.ceil(win.row_off + win.height)) + 2)
        padded = Window(col_off, row_off, col_end - col_off, row_end - row_off)
        arr = src.read(1, window=padded).astype(np.float32)
        transform = src.window_transform(padded)
        nodata = src.nodata
        if nodata is not None:
            arr = np.where(np.isclose(arr, nodata, atol=1.0), np.nan, arr)
        return arr, transform

    vsicurl_path = f"/vsicurl/{url}" if url.startswith("http") else url
    try:
        with rasterio.Env(GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR", CPL_VSIL_CURL_ALLOWED_EXTENSIONS=".tif"):
            with rasterio.open(vsicurl_path) as src:
                return _read_from_ds(src)
    except Exception as exc:
        if not allow_download_fallback or not url.startswith("http"):
            raise
        print(f"[Elevation] /vsicurl/ failed for {url} ({exc}); downloading temporary copy...")
        with tempfile.NamedTemporaryFile(suffix=".tif", delete=False) as tmp:
            tmp_path = tmp.name
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "ColoradoBikeMap/1.0"})
            with urllib.request.urlopen(req, timeout=300) as resp, open(tmp_path, "wb") as out:
                while True:
                    chunk = resp.read(1024 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
            with rasterio.open(tmp_path) as src:
                return _read_from_ds(src)
        finally:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)


def build_elevation_grid_from_tiles(
    tile_sources,
    bbox=UNIFIED_SERVICE_BBOX,
    padding_deg=DEFAULT_GRID_PADDING_DEG,
    dlat=DEFAULT_DLAT,
    dlon=DEFAULT_DLON,
    base_elev_m=DEFAULT_BASE_ELEV_M,
    scale_m=DEFAULT_SCALE_M,
):
    """Sample/mosaic GeoTIFF tile URLs or local paths into an `ElevationGrid`."""
    import numpy as np

    south, west, north, east = bbox
    min_lat = round(south - padding_deg, 6)
    max_lat = round(north + padding_deg, 6)
    min_lon = round(west - padding_deg, 6)
    max_lon = round(east + padding_deg, 6)

    rows = int(math.ceil((max_lat - min_lat) / dlat)) + 1
    cols = int(math.ceil((max_lon - min_lon) / dlon)) + 1

    lats = min_lat + np.arange(rows, dtype=np.float64) * dlat
    lons = min_lon + np.arange(cols, dtype=np.float64) * dlon

    elev_sum = np.zeros((rows, cols), dtype=np.float64)
    elev_cnt = np.zeros((rows, cols), dtype=np.uint16)

    for source in tile_sources:
        url = source["url"] if isinstance(source, dict) else str(source)
        label = source.get("title", url) if isinstance(source, dict) else url
        print(f"[Elevation] Reading window from {label}...")
        res = _open_raster_window(url, min_lon, min_lat, max_lon, max_lat)
        if res is None:
            print(f"[Elevation] Skipping non-overlapping tile {label}")
            continue
        arr, transform = res
        h, w = arr.shape
        # Rasterio affine transform for north-up geographic GeoTIFF:
        # lon = transform.c + col * transform.a
        # lat = transform.f + row * transform.e  (transform.e < 0)
        fcols = (lons - transform.c) / transform.a - 0.5
        frows = (lats - transform.f) / transform.e - 0.5

        valid_r = np.where((frows >= 0.0) & (frows <= h - 1.0001))[0]
        valid_c = np.where((fcols >= 0.0) & (fcols <= w - 1.0001))[0]
        if len(valid_r) == 0 or len(valid_c) == 0:
            continue

        fr = frows[valid_r]
        fc = fcols[valid_c]
        r0 = np.floor(fr).astype(np.int32)
        c0 = np.floor(fc).astype(np.int32)
        r1 = np.minimum(r0 + 1, h - 1)
        c1 = np.minimum(c0 + 1, w - 1)
        ty = (fr - r0)[:, np.newaxis]
        tx = (fc - c0)[np.newaxis, :]

        v00 = arr[np.ix_(r0, c0)]
        v01 = arr[np.ix_(r0, c1)]
        v10 = arr[np.ix_(r1, c0)]
        v11 = arr[np.ix_(r1, c1)]

        interp = (
            v00 * (1.0 - tx) * (1.0 - ty)
            + v01 * tx * (1.0 - ty)
            + v10 * (1.0 - tx) * ty
            + v11 * tx * ty
        )
        ok = np.isfinite(interp) & (interp > -500.0) & (interp < 9000.0)
        sub_r = np.ix_(valid_r, valid_c)
        elev_sum[sub_r] += np.where(ok, interp, 0.0)
        elev_cnt[sub_r] += ok.astype(np.uint16)

    with np.errstate(invalid="ignore", divide="ignore"):
        merged = np.where(elev_cnt > 0, elev_sum / np.maximum(elev_cnt, 1), np.nan)

    # Quantize to uint16
    q = np.rint((merged - base_elev_m) / scale_m)
    q = np.clip(q, 0, ELEVATION_NODATA_U16 - 1)
    q_u16 = np.where(np.isfinite(merged), q, ELEVATION_NODATA_U16).astype("<u2")

    valid_pct = float(np.mean(elev_cnt > 0) * 100.0)
    finite_vals = merged[np.isfinite(merged)]
    if finite_vals.size == 0:
        raise RuntimeError("No valid elevation samples produced from USGS 3DEP tiles")
    print(
        f"[Elevation] Built {rows}x{cols} grid ({q_u16.nbytes / 1_048_576:.2f} MB), "
        f"coverage={valid_pct:.2f}%, range={float(finite_vals.min()):.1f}m..{float(finite_vals.max()):.1f}m"
    )

    arr_out = array("H")
    arr_out.frombytes(q_u16.tobytes())
    if sys.byteorder != "little":
        arr_out.byteswap()

    return ElevationGrid(
        rows=rows,
        cols=cols,
        min_lat=min_lat,
        min_lon=min_lon,
        dlat=dlat,
        dlon=dlon,
        base_elev_m=base_elev_m,
        scale_m=scale_m,
        data=arr_out,
    )


def sync_elevation_data(backend_dir=BACKEND_DIR, bbox=UNIFIED_SERVICE_BBOX, local_tifs=None):
    out_path = os.path.join(backend_dir, ELEVATION_GRID_FILENAME)
    if local_tifs:
        tile_sources = [{"title": os.path.basename(p), "url": p} for p in local_tifs]
    else:
        tile_sources = query_tnm_3dep_tiles(bbox=bbox)
        print(f"[Elevation] Selected {len(tile_sources)} USGS 3DEP 1/3 arc-second tiles:")
        for t in tile_sources:
            print(f"  - {t['cell']}: {t['title']} ({t['url']})")

    grid = build_elevation_grid_from_tiles(tile_sources, bbox=bbox)
    grid.save(out_path)
    print(f"[Elevation] Saved {out_path} ({os.path.getsize(out_path) / 1_048_576:.2f} MB)")
    success, reason = invalidate_graph_cache(UNIFIED_GRAPH_ID)
    print(f"[Elevation] Graph cache invalidation for {UNIFIED_GRAPH_ID}: {reason} (ok={success})")
    return out_path


def main():
    parser = argparse.ArgumentParser(description="Build compact USGS 3DEP elevation grid for Front Range")
    parser.add_argument("--backend-dir", default=BACKEND_DIR, help="Output directory (default: backend/)")
    parser.add_argument("--tif", action="append", default=None, help="Optional local GeoTIFF path(s) instead of USGS TNM API")
    args = parser.parse_args()
    sync_elevation_data(backend_dir=args.backend_dir, local_tifs=args.tif)


if __name__ == "__main__":
    main()
