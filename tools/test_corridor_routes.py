#!/usr/bin/env python3
"""Broomfield & Front Range cross-corridor routing regression suite.

Exercises real routes against the running backend (`http://localhost:8081/api` by default)
to catch regressions in:
- Sheridan Blvd Underpass preference over 6-lane arterial signals
- 120th Ave, Midway Blvd, and US-287 crossing protection & arterial avoidance
- US-36 Bikeway (Boulder <-> Broomfield) continuous low-stress corridor
- Boulder <-> Superior / Louisville / Lafayette (seam + Boulder County BLTS/DRCOG)
- Lafayette <-> Erie and Broomfield <-> Westminster corridor coverage
"""

import argparse
import os
import sys
import urllib.error
import urllib.request
import json


DEFAULT_API_BASE = os.environ.get("ROUTER_API_BASE", "http://localhost:8081/api")


def post_route(api_base, start, end, waypoints=None, region="front_range", weights=None):
    payload = {
        "start_lat": start[0],
        "start_lon": start[1],
        "end_lat": end[0],
        "end_lon": end[1],
        "waypoints": waypoints or [],
        "region": region,
    }
    if weights is not None:
        payload["weights"] = weights
    req = urllib.request.Request(
        f"{api_base.rstrip('/')}/route",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "CorridorRegressionSuite/1.0"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def summarize_route(data):
    segments = data.get("segments", [])
    total_m = float(data.get("total_length_meters") or 0.0)
    by_type = {}
    high_stress_m = 0.0
    unsafe_crossings = 0
    street_names = set()
    for seg in segments:
        seg_type = seg.get("type", "unknown")
        length = float(seg.get("length") or 0.0)
        by_type[seg_type] = by_type.get(seg_type, 0.0) + length
        if seg.get("bikestress") == "High" and seg_type not in {"separated_path", "crossing_safe"}:
            high_stress_m += length
        if seg_type == "crossing_unsafe":
            unsafe_crossings += 1
        name = (seg.get("name") or "").strip()
        if name:
            street_names.add(name)
    sep_m = by_type.get("separated_path", 0.0)
    quiet_m = sep_m + by_type.get("residential", 0.0) + by_type.get("sharrow_minor", 0.0) + by_type.get("crossing_safe", 0.0)
    busy_road_m = by_type.get("busy_undesignated", 0.0) + by_type.get("busy_with_sharrow", 0.0) + by_type.get("sidewalk_forced", 0.0)
    coords = [pt for seg in segments for pt in (seg.get("coords") or [])]
    lats = [pt[0] for pt in coords]
    return {
        "total_m": total_m,
        "miles": total_m / 1609.344,
        "sep_pct": (sep_m / total_m * 100.0) if total_m else 0.0,
        "quiet_pct": (quiet_m / total_m * 100.0) if total_m else 0.0,
        "busy_road_m": busy_road_m,
        "high_stress_m": high_stress_m,
        "unsafe_crossings": unsafe_crossings,
        "by_type": by_type,
        "names": street_names,
        "min_lat": min(lats) if lats else None,
        "max_lat": max(lats) if lats else None,
        "coords": coords,
    }


SCENARIOS = [
    {
        "name": "Sheridan Blvd Underpass (Highland Park <-> Country Vista)",
        "start": (39.9219, -105.0598),
        "end": (39.9218, -105.0468),
        "max_miles": 2.5,
        "max_busy_road_m": 150.0,
        "max_unsafe_crossings": 0,
        "min_quiet_pct": 75.0,
        "forbid_street_substr": ["Sheridan Boulevard", "Sheridan Blvd"],
    },
    {
        "name": "120th Ave Crossing Avoidance (Broomfield Commons <-> 120th South)",
        "start": (39.9270, -105.0800),
        "end": (39.9085, -105.0725),
        "max_miles": 3.5,
        "max_busy_road_m": 250.0,
        "max_unsafe_crossings": 0,
        "min_quiet_pct": 65.0,
    },
    {
        "name": "Midway Blvd Corridor (Community Park <-> Broomfield Commons)",
        "start": (39.9188, -105.0865),
        "end": (39.9275, -105.0600),
        "max_miles": 3.5,
        "max_busy_road_m": 200.0,
        "max_unsafe_crossings": 0,
        "min_quiet_pct": 70.0,
    },
    {
        "name": "US-287 East-West Crossing (Broomfield West <-> East)",
        "start": (39.9360, -105.1050),
        "end": (39.9360, -105.0780),
        "max_miles": 3.5,
        "max_busy_road_m": 250.0,
        "max_unsafe_crossings": 0,
        "min_quiet_pct": 65.0,
    },
    {
        "name": "US-36 Bikeway (Boulder Table Mesa -> Broomfield Commons)",
        "start": (40.0085, -105.2435),
        "end": (39.9270, -105.0800),
        "waypoints": [[39.963, -105.166], [39.946, -105.125]],
        "min_miles": 10.0,
        "max_miles": 18.0,
        "max_busy_road_m": 500.0,
        "max_unsafe_crossings": 0,
        "min_sep_pct": 65.0,
    },
    {
        "name": "Boulder -> Louisville -> Lafayette (Seam & Coal Creek Corridor)",
        "start": (39.9985, -105.2470),
        "end": (39.9945, -105.0895),
        "waypoints": [[39.9745, -105.1675], [39.9780, -105.1325]],
        "min_miles": 8.0,
        "max_miles": 16.0,
        "max_busy_road_m": 600.0,
        "max_unsafe_crossings": 0,
        "min_quiet_pct": 70.0,
    },
    {
        "name": "Lafayette -> Old Town Erie (North Corridor Expansion)",
        "start": (39.9945, -105.0895),
        "end": (40.0503, -105.0500),
        "min_miles": 4.0,
        "max_miles": 9.5,
        "max_busy_road_m": 500.0,
        # Coal Creek Trail in Erie includes a few unmarked tertiary/collector trail crossings
        # that are intentionally preserved as crossing_unsafe instead of masked as separated_path.
        "max_unsafe_crossings": 4,
        "min_quiet_pct": 65.0,
    },
    {
        "name": "Broomfield -> Westminster / Standley Lake (South Corridor Expansion)",
        "start": (39.9145, -105.0870),
        "end": (39.8650, -105.0850),
        "min_miles": 3.0,
        "max_miles": 8.5,
        "max_busy_road_m": 600.0,
        "max_unsafe_crossings": 0,
        "min_quiet_pct": 60.0,
    },
    {
        "name": "Highway 7 / CO-7 Crossing (Lafayette -> Erie Commons)",
        "start": (40.0055, -105.0850),
        "end": (40.0365, -105.0525),
        "min_miles": 3.0,
        "max_miles": 8.0,
        "max_busy_road_m": 150.0,
        "max_unsafe_crossings": 0,
        "min_quiet_pct": 80.0,
        "min_sep_pct": 65.0,
    },
    {
        "name": "Dillon Rd Crossing (Louisville Coal Creek -> Rock Creek Farm)",
        "start": (39.9690, -105.1250),
        "end": (39.9506, -105.0935),
        "min_miles": 2.0,
        "max_miles": 7.0,
        "max_busy_road_m": 150.0,
        "max_unsafe_crossings": 0,
        "min_quiet_pct": 80.0,
        "min_sep_pct": 65.0,
    },
    {
        "name": "McCaslin Blvd Crossing (Superior Rock Creek West -> East)",
        "start": (39.9460, -105.1740),
        "end": (39.9460, -105.1540),
        "max_miles": 3.5,
        "max_busy_road_m": 100.0,
        "max_unsafe_crossings": 0,
        "min_quiet_pct": 85.0,
        "forbid_street_substr": ["McCaslin Boulevard", "McCaslin Blvd"],
    },
    {
        "name": "South Boulder Rd Corridor (Table Mesa -> Old Town Louisville)",
        "start": (39.9850, -105.2350),
        "end": (39.9780, -105.1325),
        "min_miles": 5.0,
        "max_miles": 9.5,
        "max_busy_road_m": 150.0,
        "max_unsafe_crossings": 0,
        "min_quiet_pct": 85.0,
        "min_sep_pct": 65.0,
    },
    {
        "name": "Big Dry Creek Trail (Westminster -> Broomfield Big Dry Creek)",
        "start": (39.8880, -105.0720),
        "end": (39.9272, -105.0099),
        "min_miles": 4.0,
        "max_miles": 8.0,
        "max_busy_road_m": 150.0,
        "max_unsafe_crossings": 0,
        "min_quiet_pct": 85.0,
        "min_sep_pct": 75.0,
    },
    {
        "name": "Broomfield West of Sheridan -> Broadlands East Park (North Sheridan Street Crossing)",
        "start": (39.9315, -105.0615),
        "end": (39.954637, -105.025471),
        "max_miles": 4.0,
        "max_busy_road_m": 150.0,
        "max_unsafe_crossings": 0,
        "min_quiet_pct": 85.0,
        "min_lat": 39.9295,
        "require_initial_north": True,
        "require_sheridan_crossing_north_of": 39.9350,
    },
    {
        "name": "Broomfield West of Sheridan -> Broadlands East Park (Trail-Preferring Weights)",
        "start": (39.9315, -105.0615),
        "end": (39.954637, -105.025471),
        "weights": {"separated_path": 0.1, "offstreet_multiuse": 0.3},
        "max_miles": 4.0,
        "max_busy_road_m": 150.0,
        "max_unsafe_crossings": 0,
        "min_quiet_pct": 85.0,
        "min_lat": 39.9295,
        "require_initial_north": True,
        "require_sheridan_crossing_north_of": 39.9350,
    },
]


def main():
    parser = argparse.ArgumentParser(description="Run Broomfield & Front Range corridor routing regressions")
    parser.add_argument("--api-base", default=DEFAULT_API_BASE)
    args = parser.parse_args()

    failures = []
    for sc in SCENARIOS:
        try:
            data = post_route(
                args.api_base,
                sc["start"],
                sc["end"],
                sc.get("waypoints"),
                weights=sc.get("weights"),
            )
        except Exception as exc:
            print(f"[FAIL] {sc['name']}: request error: {exc}")
            failures.append(sc["name"])
            continue

        s = summarize_route(data)
        errs = []
        if s["total_m"] <= 0:
            errs.append("empty route")
        if "min_miles" in sc and s["miles"] < sc["min_miles"]:
            errs.append(f"too short: {s['miles']:.2f} mi < {sc['min_miles']} mi")
        if "max_miles" in sc and s["miles"] > sc["max_miles"]:
            errs.append(f"too long: {s['miles']:.2f} mi > {sc['max_miles']} mi")
        if "max_busy_road_m" in sc and s["busy_road_m"] > sc["max_busy_road_m"]:
            errs.append(f"busy_road={s['busy_road_m']:.0f}m > {sc['max_busy_road_m']:.0f}m")
        if "max_unsafe_crossings" in sc and s["unsafe_crossings"] > sc["max_unsafe_crossings"]:
            errs.append(f"unsafe_crossings={s['unsafe_crossings']} > {sc['max_unsafe_crossings']}")
        if "min_sep_pct" in sc and s["sep_pct"] < sc["min_sep_pct"]:
            errs.append(f"sep_pct={s['sep_pct']:.1f}% < {sc['min_sep_pct']}%")
        if "min_quiet_pct" in sc and s["quiet_pct"] < sc["min_quiet_pct"]:
            errs.append(f"quiet_pct={s['quiet_pct']:.1f}% < {sc['min_quiet_pct']}%")
        if "min_lat" in sc and s["min_lat"] is not None and s["min_lat"] < sc["min_lat"]:
            errs.append(f"detoured south: min_lat={s['min_lat']:.5f} < {sc['min_lat']:.5f}")
        if sc.get("require_initial_north"):
            # Verify the first ~400m of travel advances north rather than backtracking south
            dist_so_far = 0.0
            probe_lat = None
            start_lat = s["coords"][0][0] if s["coords"] else sc["start"][0]
            for seg in data.get("segments", []):
                dist_so_far += float(seg.get("length") or 0.0)
                seg_coords = seg.get("coords") or []
                if seg_coords and dist_so_far >= 350.0:
                    probe_lat = seg_coords[-1][0]
                    break
            if probe_lat is None or probe_lat <= start_lat:
                errs.append(f"did not head north initially: start_lat={start_lat:.5f}, probe_lat={probe_lat}")
        if "require_sheridan_crossing_north_of" in sc:
            min_cross_lat = sc["require_sheridan_crossing_north_of"]
            sheridan_crossings = [
                seg for seg in data.get("segments", [])
                if "sheridan" in (seg.get("name") or "").lower()
                and seg.get("type") == "crossing_safe"
                and (seg.get("coords") or [[0.0]])[0][0] >= min_cross_lat
            ]
            if not sheridan_crossings:
                errs.append(f"missing safe Sheridan street crossing north of lat={min_cross_lat:.4f}")
        for forbidden in sc.get("forbid_street_substr", []):
            # Allow synthetic crossings named "<Street> Crossing", reject riding along the arterial itself
            riding_forbidden = [
                seg for seg in data.get("segments", [])
                if forbidden.lower() in (seg.get("name") or "").lower()
                and seg.get("type") not in {"separated_path", "crossing_safe"}
            ]
            forbidden_m = sum(float(seg.get("length") or 0.0) for seg in riding_forbidden)
            if forbidden_m > 30.0:
                errs.append(f"rode {forbidden_m:.0f}m on forbidden arterial '{forbidden}'")

        status = "PASS" if not errs else "FAIL"
        print(
            f"[{status}] {sc['name']} | {s['miles']:.2f} mi | "
            f"sep={s['sep_pct']:.1f}% quiet={s['quiet_pct']:.1f}% "
            f"busy={s['busy_road_m']:.0f}m unsafe_x={s['unsafe_crossings']}"
        )
        if errs:
            for e in errs:
                print(f"       -> {e}")
            failures.append(sc["name"])

    if failures:
        print(f"\n{len(failures)}/{len(SCENARIOS)} corridor regression checks failed.")
        return 1
    print(f"\nAll {len(SCENARIOS)}/{len(SCENARIOS)} corridor regression checks passed!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
