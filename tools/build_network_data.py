"""Cut the two compact data files the operator console needs out of the
132 MB graphml and the OSM signal export.

    python tools/build_network_data.py <graphml> <signals.geojson> <out_dir>

(most people want tools/new_city.py, which calls this and writes city.json)

writes into <out_dir>
  roads.json.gz               trunk / primary / secondary / tertiary roads
                              (nodes, edges, geometry, names): the routing
                              graph and the city-wide map layer
  signals.json                every OSM signal, with the names of the roads
                              meeting at it (so a junction can be named by
                              its cross street) and a pedestrian-crossing flag
"""
from __future__ import annotations

import ast
import collections
import gzip
import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from sccp.network.loader import haversine_m  # noqa: E402

NS = "{http://graphml.graphdrawing.org/xmlns}"
MAJOR = ("trunk", "primary", "secondary", "tertiary")


def clean_name(raw: str) -> str:
    raw = (raw or "").strip()
    if raw.startswith("["):
        try:
            return " / ".join(str(x) for x in ast.literal_eval(raw))
        except (ValueError, SyntaxError):
            return raw.strip("[]'\" ")
    return raw


def parse(graphml: str):
    keys, nodes, edges = {}, {}, []
    for _, el in ET.iterparse(graphml, events=("end",)):
        tag = el.tag.replace(NS, "")
        if tag == "key":
            keys[el.get("id")] = el.get("attr.name")
        elif tag == "node":
            d = {keys[c.get("key")]: c.text for c in el}
            nodes[el.get("id")] = (float(d["y"]), float(d["x"]))
            el.clear()
        elif tag == "edge":
            d = {keys[c.get("key")]: c.text for c in el}
            pts = None
            g = d.get("geometry") or ""
            if g.startswith("LINESTRING"):
                body = g[g.index("(") + 1:-1]
                pts = [[round(float(b), 5), round(float(a), 5)]
                       for a, b in (p.split() for p in body.split(","))]
            edges.append({"u": el.get("source"), "v": el.get("target"),
                          "len": float(d.get("length", 0)),
                          "hw": d.get("highway", ""),
                          "name": clean_name(d.get("name", "")),
                          "pts": pts})
            el.clear()
    return nodes, edges


def main(graphml: str, geojson: str, out_dir: str | Path) -> dict:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    nodes, edges = parse(graphml)
    major = [e for e in edges if any(m in e["hw"] for m in MAJOR)]
    used = sorted({n for e in major for n in (e["u"], e["v"])})
    idx = {n: i for i, n in enumerate(used)}
    names: dict[str, int] = {}
    out = {
        "nodes": [[round(nodes[n][0], 5), round(nodes[n][1], 5)] for n in used],
        "edges": [[idx[e["u"]], idx[e["v"]], round(e["len"], 3),
                   0 if "trunk" in e["hw"] else 1 if "primary" in e["hw"]
                   else 2 if "secondary" in e["hw"] else 3,
                   names.setdefault(e["name"], len(names)),
                   e["pts"] if e["pts"] and len(e["pts"]) > 2 else 0]
                  for e in major],
    }
    out["names"] = [n for n, _ in sorted(names.items(), key=lambda x: x[1])]
    with gzip.open(out_dir / "roads.json.gz", "wt", encoding="utf-8",
                   compresslevel=9) as f:
        json.dump(out, f, separators=(",", ":"))

    # signals: names of every road meeting at the nearest node
    grid = collections.defaultdict(list)
    for k, (a, b) in nodes.items():
        grid[(int(a * 500), int(b * 500))].append(k)
    inc: dict[str, set] = collections.defaultdict(set)
    for e in edges:
        if e["name"]:
            inc[e["u"]].add(e["name"])
            inc[e["v"]].add(e["name"])
    gj = json.loads(Path(geojson).read_text(encoding="utf-8"))
    sigs = []
    for ft in gj["features"]:
        if ft.get("geometry", {}).get("type") != "Point":
            continue
        lon, lat = ft["geometry"]["coordinates"][:2]
        p = ft["properties"]
        best, bd = None, 1e9
        cx, cy = int(lat * 500), int(lon * 500)
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for k in grid[(cx + dx, cy + dy)]:
                    d = haversine_m(lat, lon, *nodes[k])
                    if d < bd:
                        best, bd = k, d
        roads = sorted(inc[best]) if best and bd <= 40 else []
        sigs.append({"id": p.get("@id", ft.get("id", "")),
                     "lat": round(lat, 6), "lon": round(lon, 6),
                     "name": p.get("name", ""),
                     "crossing": p.get("crossing") is not None
                     or p.get("crossing:signals") is not None,
                     "roads": roads})
    (out_dir / "signals.json").write_text(
        json.dumps(sigs, separators=(",", ":")), encoding="utf-8")
    print(f"{len(used)} major nodes, {len(major)} major edges, "
          f"{len(sigs)} signals")
    lats = [nodes[n][0] for n in used]
    lons = [nodes[n][1] for n in used]
    return {"nodes": len(used), "edges": len(major), "signals": len(sigs),
            "south": min(lats), "north": max(lats),
            "west": min(lons), "east": max(lons)}


if __name__ == "__main__":
    if len(sys.argv) != 4:
        sys.exit(__doc__)
    main(*sys.argv[1:4])
