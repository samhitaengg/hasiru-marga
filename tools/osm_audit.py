"""Extract OSM signal nodes, compare with an existing dataset, or download a road graph."""
import argparse
import csv
import hashlib
import json
import math
from datetime import datetime, timezone
from pathlib import Path
import urllib.error
import urllib.parse
import urllib.request

ENDPOINT = "https://overpass-api.de/api/interpreter"
BBOX = (12.8, 77.4, 13.2, 77.8)  # south, west, north, east


def utc():
    return datetime.now(timezone.utc).isoformat()


def dump(path, data):
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def query_for(bbox):
    return '[out:json][timeout:120];\nnode["highway"="traffic_signals"](' + ",".join(map(str, bbox)) + ');\nout body;\n'


def download(query, endpoint):
    req = urllib.request.Request(endpoint, data=urllib.parse.urlencode({"data": query}).encode(),
        headers={"User-Agent": "HasiruMargaResearch/0.1 (Samhita Engineering; https://www.samhitaengg.com)",
                 "Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=180) as response:
        return response.read()


def read_nodes(doc, bbox):
    if not isinstance(doc, dict) or "elements" not in doc or doc.get("remark"):
        raise ValueError("Invalid or incomplete Overpass response (check remark/timeout).")
    s, w, n, e = bbox
    nodes = {}
    for item in doc["elements"]:
        if item.get("type") != "node" or item.get("tags", {}).get("highway") != "traffic_signals":
            continue
        ident = str(item["id"])
        lat, lon = float(item["lat"]), float(item["lon"])
        if not (s <= lat <= n and w <= lon <= e):
            raise ValueError("Node outside requested bounding box: " + ident)
        if ident in nodes:
            raise ValueError("Duplicate OSM node: " + ident)
        nodes[ident] = {"type": "Feature", "id": "node/" + ident,
            "properties": {**item.get("tags", {}), "@id": "node/" + ident},
            "geometry": {"type": "Point", "coordinates": [lon, lat]}}
    if not nodes:
        raise ValueError("No traffic signal nodes returned.")
    return nodes


def existing_nodes(doc):
    nodes = {}
    if isinstance(doc, dict) and doc.get("type") == "FeatureCollection":
        for f in doc["features"]:
            if f.get("geometry", {}).get("type") != "Point":
                continue
            ident = str(f.get("id") or f.get("properties", {}).get("@id", ""))
            if not ident.startswith("node/") or not ident[5:].isdigit():
                raise ValueError("Existing GeoJSON has a feature without an OSM node ID.")
            lon, lat = f["geometry"]["coordinates"][:2]
            if ident[5:] in nodes:
                raise ValueError("Duplicate existing ID: " + ident)
            nodes[ident[5:]] = (float(lat), float(lon))
    elif isinstance(doc, list):
        for f in doc:
            ident = str(f.get("id", ""))
            if not ident.startswith("node/") or not ident[5:].isdigit():
                raise ValueError("Existing list has a record without an OSM node ID.")
            if ident[5:] in nodes:
                raise ValueError("Duplicate existing ID: " + ident)
            nodes[ident[5:]] = (float(f["lat"]), float(f["lon"]))
    else:
        raise ValueError("Expected GeoJSON FeatureCollection or enriched signal list.")
    return nodes


def distance(a, b):
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    h = math.sin((lat2-lat1)/2)**2 + math.cos(lat1)*math.cos(lat2)*math.sin((lon2-lon1)/2)**2
    return 6371000 * 2 * math.asin(min(1, math.sqrt(h)))


def compare(old, new, out, tolerance):
    rows = []
    counts = {"old_only": 0, "new_only": 0, "matched_within_tolerance": 0, "moved": 0}
    for ident in sorted(old.keys() | new.keys(), key=int):
        a = old.get(ident)
        feature = new.get(ident)
        b = tuple(reversed(feature["geometry"]["coordinates"])) if feature else None
        d = distance(a, b) if a and b else None
        status = "new_only" if not a else "old_only" if not b else "moved" if d > tolerance else "matched_within_tolerance"
        counts[status] += 1
        rows.append([ident, status, *(a or ("", "")), *(b or ("", "")), round(d, 2) if d is not None else ""])
    with (out / "signal_comparison.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["osm_node_id", "status", "old_lat", "old_lon", "new_lat", "new_lon", "distance_m"])
        writer.writerows(rows)
    return counts


def new_dir(path):
    path.mkdir(parents=True, exist_ok=False)


def signals(args):
    bbox = tuple(args.bbox)
    s, w, n, e = bbox
    if not (-90 <= s < n <= 90 and -180 <= w < e <= 180):
        raise ValueError("Invalid bounding box.")
    query = query_for(bbox)
    if args.input:
        raw = Path(args.input).read_bytes()
        mode = "offline_import_unverified"
    else:
        raw = download(query, args.endpoint)
        mode = "overpass_http"
    doc = json.loads(raw)
    nodes = read_nodes(doc, bbox)
    old = existing_nodes(json.loads(Path(args.existing).read_text(encoding="utf-8"))) if args.existing else None
    out = Path(args.out)
    new_dir(out)
    (out / "query.overpassql").write_text(query, encoding="utf-8")
    (out / "overpass_raw.json").write_bytes(raw)
    dump(out / "signals.geojson", {"type": "FeatureCollection",
        "copyright": "© OpenStreetMap contributors, ODbL 1.0",
        "features": [nodes[k] for k in sorted(nodes, key=int)]})
    manifest = {"created_utc": utc(), "mode": mode, "endpoint": None if args.input else args.endpoint,
        "bbox_south_west_north_east": bbox, "osm_base_timestamp": doc.get("osm3s", {}).get("timestamp_osm_base"),
        "input_file": Path(args.input).name if args.input else None,
        "query_applied_by_tool": not bool(args.input),
        "source": "OpenStreetMap via Overpass; offline imports require independent source verification",
        "license": "ODbL-1.0", "attribution": "© OpenStreetMap contributors",
        "copyright_url": "https://www.openstreetmap.org/copyright", "node_count": len(nodes)}
    if old is not None:
        manifest["comparison"] = {"existing_sha256": sha(Path(args.existing)),
            "tolerance_m": args.tolerance, **compare(old, nodes, out, args.tolerance)}
    manifest["sha256"] = {p.name: sha(p) for p in sorted(out.iterdir()) if p.is_file()}
    dump(out / "manifest.json", manifest)
    print(json.dumps(manifest, indent=2))


def roads(args):
    try:
        import osmnx as ox
    except ImportError:
        raise ValueError('Install optional dependency with: python -m pip install "osmnx>=2,<3"')
    s, w, n, e = args.bbox
    if not (-90 <= s < n <= 90 and -180 <= w < e <= 180):
        raise ValueError("Invalid bounding box.")
    out = Path(args.out)
    if out.exists():
        raise ValueError("Output directory exists; choose a new path.")
    # OSMnx uses west, south, east, north. This is a processed graph.
    graph = ox.graph_from_bbox((w, s, e, n), network_type="drive", simplify=True, retain_all=True)
    new_dir(out)
    ox.save_graphml(graph, filepath=out / "bengaluru_drive.graphml")
    dump(out / "manifest.json", {"created_utc": utc(), "source": "OpenStreetMap via OSMnx",
        "license": "ODbL-1.0", "attribution": "© OpenStreetMap contributors",
        "copyright_url": "https://www.openstreetmap.org/copyright",
        "osmnx_version": ox.__version__, "network_type": "drive", "simplify": True,
        "retain_all": True, "bbox_south_west_north_east": args.bbox,
        "nodes": len(graph), "edges": graph.number_of_edges(),
        "sha256": {"bengaluru_drive.graphml": sha(out / "bengaluru_drive.graphml")}})
    print("Saved processed OSMnx graph to", out)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sig = sub.add_parser("signals")
    sig.add_argument("--out", required=True)
    sig.add_argument("--bbox", nargs=4, type=float, default=BBOX, metavar=("S", "W", "N", "E"))
    sig.add_argument("--endpoint", default=ENDPOINT)
    sig.add_argument("--input", help="Overpass JSON downloaded independently; provenance must be verified")
    sig.add_argument("--existing", help="Existing signals.geojson or enriched signals JSON")
    sig.add_argument("--tolerance", type=float, default=5.0, help="Comparison tolerance in metres")
    rd = sub.add_parser("roads")
    rd.add_argument("--out", required=True)
    rd.add_argument("--bbox", nargs=4, type=float, default=BBOX, metavar=("S", "W", "N", "E"))
    args = parser.parse_args()
    if getattr(args, "tolerance", 0) < 0:
        parser.error("Tolerance must be non-negative.")
    try:
        (signals if args.command == "signals" else roads)(args)
    except (OSError, ValueError, KeyError, urllib.error.URLError) as exc:
        parser.exit(1, "Error: " + str(exc) + "\n")


if __name__ == "__main__":
    main()
