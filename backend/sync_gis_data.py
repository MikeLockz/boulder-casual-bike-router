import argparse
import datetime
import hashlib
import json
import os
import tempfile
import urllib.parse
import urllib.request
from graph_cache import UNIFIED_GRAPH_ID, invalidate_graph_cache


BOULDER_DATASETS = {
    "boulder_bike_stress_data.json": "https://opendata.arcgis.com/datasets/e20bc9b72c3b4d0fac167d722a7cf1b7_0.geojson",
    "boulder_bike_offstreet_data.json": "https://opendata.arcgis.com/datasets/8cae0bbbd3154abe8264fa349b8f245f_0.geojson",
    "boulder_playground_data.json": "https://opendata.arcgis.com/datasets/b1297c2328b343528f70dfd78c6de459_1.geojson",
}

BROOMFIELD_TRAILS_ITEM_ID = "a3e0fb66f336431d8de7a72e143e2ee7"
BROOMFIELD_TRAILS_URL = "https://services1.arcgis.com/vXSRPZbyyOmH9pek/arcgis/rest/services/Trails/FeatureServer/0/query"
BROOMFIELD_TRAILS_CACHE = "broomfield_bike_offstreet_data.json"
BROOMFIELD_STREETS_URL = "https://services1.arcgis.com/vXSRPZbyyOmH9pek/arcgis/rest/services/Streets/FeatureServer/0/query"
BROOMFIELD_BIKE_LANES_URL = "https://services1.arcgis.com/vXSRPZbyyOmH9pek/arcgis/rest/services/Bike_Lanes/FeatureServer/0/query"
BROOMFIELD_LOW_STRESS_URL = "https://services1.arcgis.com/vXSRPZbyyOmH9pek/arcgis/rest/services/Low_Stress_Network/FeatureServer/0/query"
BROOMFIELD_STRESS_CACHE = "broomfield_bike_stress_data.json"
BROOMFIELD_PAGE_SIZE = 1000

BROOMFIELD_STREET_STRESS_MAP = {
    "local": "Low",
    "connector": "Medium",
    "minor arterial": "High",
    "major arterial": "High",
    "primary arterial": "High",
    "regional arterial": "High",
    "freeway": "High",
}


def request_json(url, params=None):
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    request = urllib.request.Request(url, headers={"User-Agent": "BoulderCasualBikeRouter/1.0"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.loads(response.read().decode("utf-8"))


def atomic_json_write(path, data):
    directory = os.path.dirname(path)
    with tempfile.NamedTemporaryFile("w", dir=directory, delete=False, suffix=".tmp") as handle:
        json.dump(data, handle, separators=(",", ":"))
        temp_path = handle.name
    os.replace(temp_path, path)
    os.chmod(path, 0o644)


def iter_line_coordinates(geometry):
    if geometry.get("type") == "LineString":
        yield geometry.get("coordinates", [])
    elif geometry.get("type") == "MultiLineString":
        yield from geometry.get("coordinates", [])


def normalize_broomfield_trail(feature):
    properties = feature.get("properties") or {}
    status = str(properties.get("STATUS") or "").strip().upper()
    bike_allowed = str(properties.get("BAT_BIKE") or "").strip().lower()
    geometry = feature.get("geometry") or {}
    if status != "EXISTING" or bike_allowed not in {"yes", "y", "true", "1"}:
        return None
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None

    trail_type = str(properties.get("TRAIL_TYPE") or properties.get("BAT_TRAILTYPE") or "").strip()
    surface_type = str(properties.get("BAT_SURTYPE") or "").strip()
    facility_types = {
        "multi-use path": "Multi-Use Path",
        "soft surface trail": "Soft Surface Trail",
        "on-street bike lane": "On-Street Bike Lane",
        "detached sidewalk": "Sidewalk",
        "attached sidewalk": "Sidewalk",
        "8ft attached sidewalk": "Sidewalk",
        "cross-walk": "Pedestrian Path",
    }
    facility_type = facility_types.get(trail_type.lower())
    if facility_type is None:
        return None
    normalized = dict(properties)
    normalized.update({
        "FACILITYTYPE": facility_type,
        "BICYCLES": "Yes",
        "EBIKE": "Yes",
        "NAME": properties.get("SITE_NAME") or properties.get("ALTERNATE_NAME") or "Unnamed Broomfield Trail",
        "SOURCE_REGION": "broomfield",
        "SOURCE_TRAIL_TYPE": trail_type,
        "SOURCE_SURFACE_TYPE": surface_type,
        "COMFORT_CLASS": "soft_surface" if "soft" in surface_type.lower() else "hard_surface",
    })
    return {"type": "Feature", "id": feature.get("id"), "geometry": geometry, "properties": normalized}


def validate_line_collection(features):
    if not features:
        raise ValueError("Broomfield Trails returned no eligible bike trail features")
    bounds = [180.0, 90.0, -180.0, -90.0]
    coordinate_count = 0
    for feature in features:
        for line in iter_line_coordinates(feature["geometry"]):
            for coordinate in line:
                if len(coordinate) < 2:
                    raise ValueError("Trail geometry contains an invalid coordinate")
                lon, lat = coordinate[:2]
                if not (-180 <= lon <= 180 and -90 <= lat <= 90):
                    raise ValueError("Trail geometry is not WGS84")
                bounds = [min(bounds[0], lon), min(bounds[1], lat), max(bounds[2], lon), max(bounds[3], lat)]
                coordinate_count += 1
    if coordinate_count == 0:
        raise ValueError("Broomfield Trails contains no line coordinates")
    return bounds


def fetch_arcgis_geojson_pages(url, where="1=1", out_fields="*", order_by="OBJECTID"):
    features = []
    offset = 0
    while True:
        page = request_json(url, {
            "where": where,
            "outFields": out_fields,
            "returnGeometry": "true",
            "outSR": 4326,
            "f": "geojson",
            "orderByFields": order_by,
            "resultOffset": offset,
            "resultRecordCount": BROOMFIELD_PAGE_SIZE,
        })
        page_features = page.get("features", [])
        features.extend(page_features)
        if len(page_features) < BROOMFIELD_PAGE_SIZE:
            break
        offset += len(page_features)
    return features


def normalize_broomfield_street_stress(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    func_class = str(properties.get("FUNCTIONAL_CLASS") or "").strip()
    stress = BROOMFIELD_STREET_STRESS_MAP.get(func_class.lower())
    if not stress:
        return None
    street_name = (properties.get("FULL_STREETNAME") or properties.get("STREET_NAME") or "Unnamed Street").strip()
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": geometry,
        "properties": {
            "BIKESTRESS": stress,
            "FACILITYTYPE": "None",
            "STREETNAME": street_name,
            "SOURCE_REGION": "broomfield",
            "SOURCE_LAYER": "Streets",
            "SOURCE_CLASS": func_class,
        },
    }


def normalize_broomfield_bike_lane(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    status = str(properties.get("Trail_Status") or "").strip().lower()
    if status != "existing lane":
        return None
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": geometry,
        "properties": {
            "BIKESTRESS": "None",
            "FACILITYTYPE": "On-Street Bike Lane",
            "STREETNAME": "Broomfield Bike Lane",
            "SOURCE_REGION": "broomfield",
            "SOURCE_LAYER": "Bike_Lanes",
            "SOURCE_CLASS": properties.get("Trail_Type") or "On-street Bike Lane",
        },
    }


def normalize_broomfield_low_stress_onstreet(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    corridor_type = str(properties.get("Type") or "").strip().lower()
    if corridor_type != "on-street bike":
        return None
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": geometry,
        "properties": {
            "BIKESTRESS": "Low",
            "FACILITYTYPE": "Designated Bike Route",
            "STREETNAME": "Broomfield Low-Stress Bikeway",
            "SOURCE_REGION": "broomfield",
            "SOURCE_LAYER": "Low_Stress_Network",
            "SOURCE_CLASS": properties.get("Type") or "On-Street Bike",
        },
    }


def fetch_broomfield_stress():
    where_streets = (
        "FUNCTIONAL_CLASS IN ('Local','Connector','Minor Arterial',"
        "'Major Arterial','Primary Arterial','Regional Arterial','Freeway')"
    )
    raw_streets = fetch_arcgis_geojson_pages(
        BROOMFIELD_STREETS_URL,
        where=where_streets,
        out_fields="OBJECTID,FULL_STREETNAME,STREET_NAME,FUNCTIONAL_CLASS",
        order_by="OBJECTID",
    )
    raw_bike_lanes = fetch_arcgis_geojson_pages(
        BROOMFIELD_BIKE_LANES_URL,
        where="Trail_Status = 'Existing Lane'",
        out_fields="ObjectId,Trail_Type,Trail_Status",
        order_by="ObjectId",
    )
    raw_low_stress = fetch_arcgis_geojson_pages(
        BROOMFIELD_LOW_STRESS_URL,
        where="Type = 'On-Street Bike'",
        out_fields="ObjectId,Type",
        order_by="ObjectId",
    )

    normalized = []
    normalized.extend(item for f in raw_streets if (item := normalize_broomfield_street_stress(f)))
    normalized.extend(item for f in raw_bike_lanes if (item := normalize_broomfield_bike_lane(f)))
    normalized.extend(item for f in raw_low_stress if (item := normalize_broomfield_low_stress_onstreet(f)))

    bounds = validate_line_collection(normalized)
    checksum = hashlib.sha256(json.dumps(normalized, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return {
        "type": "FeatureCollection",
        "features": normalized,
        "metadata": {
            "source_urls": [BROOMFIELD_STREETS_URL, BROOMFIELD_BIKE_LANES_URL, BROOMFIELD_LOW_STRESS_URL],
            "retrieved_at": datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z"),
            "feature_count": len(normalized),
            "bounds": bounds,
            "sha256": checksum,
        },
    }


def fetch_broomfield_trails():
    features = fetch_arcgis_geojson_pages(BROOMFIELD_TRAILS_URL, where="1=1", out_fields="*", order_by="OBJECTID")

    normalized = [item for feature in features if (item := normalize_broomfield_trail(feature))]
    bounds = validate_line_collection(normalized)
    checksum = hashlib.sha256(json.dumps(normalized, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return {
        "type": "FeatureCollection",
        "features": normalized,
        "metadata": {
            "source_item_id": BROOMFIELD_TRAILS_ITEM_ID,
            "source_url": BROOMFIELD_TRAILS_URL,
            "retrieved_at": datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z"),
            "source_feature_count": len(features),
            "feature_count": len(normalized),
            "bounds": bounds,
            "sha256": checksum,
        },
    }


def sync_boulder(backend_dir, replaced_regions):
    for filename, url in BOULDER_DATASETS.items():
        data = request_json(url)
        if not data.get("features"):
            raise ValueError(f"{filename} returned no features")
        atomic_json_write(os.path.join(backend_dir, filename), data)
        # Only trigger invalidation for graph-affecting datasets
        if filename in ["boulder_bike_stress_data.json", "boulder_bike_offstreet_data.json"]:
            replaced_regions.add("boulder")
        print(f"Saved {filename} ({len(data['features'])} features)")


def sync_broomfield(backend_dir, replaced_regions):
    trails_data = fetch_broomfield_trails()
    atomic_json_write(os.path.join(backend_dir, BROOMFIELD_TRAILS_CACHE), trails_data)
    replaced_regions.add("broomfield")
    print(f"Saved {BROOMFIELD_TRAILS_CACHE} ({len(trails_data['features'])} features)")

    stress_data = fetch_broomfield_stress()
    atomic_json_write(os.path.join(backend_dir, BROOMFIELD_STRESS_CACHE), stress_data)
    replaced_regions.add("broomfield")
    print(f"Saved {BROOMFIELD_STRESS_CACHE} ({len(stress_data['features'])} features)")


def main():
    parser = argparse.ArgumentParser(description="Refresh validated routing GIS caches")
    parser.add_argument("--boulder", action="store_true", help="refresh Boulder GIS caches")
    parser.add_argument("--broomfield", action="store_true", help="refresh Broomfield Trails cache")
    args = parser.parse_args()
    backend_dir = os.path.dirname(os.path.abspath(__file__))
    if not args.boulder and not args.broomfield:
        args.boulder = args.broomfield = True
    
    replaced_regions = set()
    try:
        if args.boulder:
            sync_boulder(backend_dir, replaced_regions)
        if args.broomfield:
            sync_broomfield(backend_dir, replaced_regions)
    finally:
        if replaced_regions:
            replaced_regions.add(UNIFIED_GRAPH_ID)
        for region_id in sorted(replaced_regions):
            success, reason = invalidate_graph_cache(region_id)
            print(f"Proactive cache invalidation for {region_id}: {reason}")


if __name__ == "__main__":
    main()
