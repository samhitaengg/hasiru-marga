"""Extract a small road subset around a corridor from the big OSMnx
graphml, so the app can draw a real map and route access legs without
loading 130 MB at runtime. Stdlib only (streaming parse).

    python tools/extract_roads.py <graphml> <out.json> [margin_m] [site_id]

site_id is one of the ids in sccp.demo.SITES (default BLR-C1).
"""
import json
import math
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from sccp.demo import SITES  # noqa: E402

NS = "{http://graphml.graphdrawing.org/xmlns}"


def main(src: str, dst: str, margin_m: float = 1200.0,
         site_id: str = "BLR-C1") -> None:
    waypoints = SITES[site_id].waypoints
    lats = [p[0] for p in waypoints]
    lons = [p[1] for p in waypoints]
    dlat = margin_m / 111_320.0
    dlon = margin_m / (111_320.0 * math.cos(math.radians(sum(lats) / len(lats))))
    box = (min(lats) - dlat, max(lats) + dlat, min(lons) - dlon, max(lons) + dlon)

    keys: dict[str, tuple[str, str]] = {}
    nodes: dict[str, tuple[float, float]] = {}
    edges = []
    for _, el in ET.iterparse(src, events=("end",)):
        tag = el.tag.replace(NS, "")
        if tag == "key":
            keys[el.get("id")] = (el.get("for"), el.get("attr.name"))
        elif tag == "node":
            d = {keys[c.get("key")][1]: c.text for c in el}
            lat, lon = float(d["y"]), float(d["x"])
            if box[0] <= lat <= box[1] and box[2] <= lon <= box[3]:
                nodes[el.get("id")] = (lat, lon)
            el.clear()
        elif tag == "edge":
            u, v = el.get("source"), el.get("target")
            if u in nodes and v in nodes:
                d = {keys[c.get("key")][1]: c.text for c in el}
                pts = None
                if d.get("geometry", "").startswith("LINESTRING"):
                    body = d["geometry"][d["geometry"].index("(") + 1:-1]
                    pts = [[round(float(b), 6), round(float(a), 6)]
                           for a, b in (p.split() for p in body.split(","))]
                edges.append({
                    "u": u, "v": v,
                    "len": round(float(d.get("length", 0)), 1),
                    "hw": d.get("highway", ""),
                    "name": d.get("name", ""),
                    "oneway": d.get("oneway", "False") == "True",
                    **({"pts": pts} if pts else {}),
                })
            el.clear()

    out = {"bbox": box,
           "nodes": {k: [round(a, 6), round(b, 6)] for k, (a, b) in nodes.items()},
           "edges": edges}
    Path(dst).write_text(json.dumps(out, separators=(",", ":")))
    print(f"nodes {len(nodes)}, edges {len(edges)}, "
          f"{Path(dst).stat().st_size / 1024:.0f} KB -> {dst}")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2],
         float(sys.argv[3]) if len(sys.argv) > 3 else 1200.0,
         sys.argv[4] if len(sys.argv) > 4 else "BLR-C1")
