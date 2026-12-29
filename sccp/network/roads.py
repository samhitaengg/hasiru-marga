"""Small road subset around a corridor (built by tools/extract_roads.py
from the full OSMnx graphml). Gives the trip advisor real along-road
access distances and gives the app a real map, with no heavy deps.
"""
from __future__ import annotations

import heapq
import json
from collections import defaultdict
from pathlib import Path
from typing import Optional

from .loader import haversine_m


class RoadSubset:
    def __init__(self, path: Optional[str | Path] = None,
                 raw: Optional[dict] = None):
        if raw is None:
            raw = json.loads(Path(path).read_text(encoding="utf-8"))
        self.bbox: tuple[float, float, float, float] = tuple(raw["bbox"])
        self.nodes: dict[str, tuple[float, float]] = {
            k: (v[0], v[1]) for k, v in raw["nodes"].items()}
        self.edges: list[dict] = raw["edges"]
        self._adj: dict[str, list[tuple[str, float]]] = defaultdict(list)
        self._adj_e: dict[str, list[tuple[str, float, int]]] = defaultdict(list)
        for i, e in enumerate(self.edges):
            self._adj[e["u"]].append((e["v"], e["len"]))
            self._adj_e[e["u"]].append((e["v"], e["len"], i))
        # node -> road name; major roads win where several meet
        rank = {"trunk": 3, "primary": 3, "secondary": 3, "tertiary": 2}
        self._names: dict[str, str] = {}
        for e in sorted(self.edges, key=lambda e: -rank.get(e["hw"], 0)):
            nm = e["name"]
            if nm and not nm.startswith("["):
                self._names.setdefault(e["u"], nm)
                self._names.setdefault(e["v"], nm)

    def contains(self, lat: float, lon: float) -> bool:
        b = self.bbox
        return b[0] <= lat <= b[1] and b[2] <= lon <= b[3]

    def nearest_node(self, lat: float, lon: float) -> str:
        return min(self.nodes,
                   key=lambda k: haversine_m(lat, lon, *self.nodes[k]))

    def distance_m(self, a: tuple[float, float],
                   b: tuple[float, float]) -> Optional[float]:
        """Shortest along-road distance between two lat/lon points, or
        None if either lies outside the subset / no path exists."""
        if not (self.contains(*a) and self.contains(*b)):
            return None
        src, dst = self.nearest_node(*a), self.nearest_node(*b)
        dist = {src: 0.0}
        pq = [(0.0, src)]
        while pq:
            d, u = heapq.heappop(pq)
            if u == dst:
                # add the walk-on stubs from the raw points to the graph
                return (d + haversine_m(*a, *self.nodes[src])
                        + haversine_m(*b, *self.nodes[dst]))
            if d > dist.get(u, float("inf")):
                continue
            for v, length in self._adj[u]:
                nd = d + length
                if nd < dist.get(v, float("inf")):
                    dist[v] = nd
                    heapq.heappush(pq, (nd, v))
        return None

    def polylines(self, classes: Optional[set[str]] = None) -> list[dict]:
        """Drawable geometry: [{'hw':..., 'pts':[[lat,lon],...]}]."""
        out = []
        for e in self.edges:
            if classes and e["hw"] not in classes:
                continue
            pts = e.get("pts") or [list(self.nodes[e["u"]]),
                                   list(self.nodes[e["v"]])]
            out.append({"hw": e["hw"], "pts": pts})
        return out

    def path(self, a: tuple[float, float],
             b: tuple[float, float]) -> list[list[float]]:
        """The drivable route from a to b as a lat/lon polyline that
        follows the real road geometry. Falls back to a straight line
        if either point is outside the subset or no route exists."""
        straight = [[a[0], a[1]], [b[0], b[1]]]
        if not (self.contains(*a) and self.contains(*b)):
            return straight
        src, dst = self.nearest_node(*a), self.nearest_node(*b)
        dist, prev = {src: 0.0}, {}
        pq = [(0.0, src)]
        while pq:
            d, u = heapq.heappop(pq)
            if u == dst:
                break
            if d > dist.get(u, float("inf")):
                continue
            for v, length, i in self._adj_e[u]:
                nd = d + length
                if nd < dist.get(v, float("inf")):
                    dist[v] = nd
                    prev[v] = (u, i)
                    heapq.heappush(pq, (nd, v))
        if dst not in dist:
            return straight
        hops = []
        n = dst
        while n != src:
            u, i = prev[n]
            hops.append((u, n, i))
            n = u
        hops.reverse()
        pts = [[a[0], a[1]]]
        for u, v, i in hops:
            geom = self.edges[i].get("pts") or [list(self.nodes[u]),
                                                list(self.nodes[v])]
            ux, uy = self.nodes[u]
            # edge geometry may be stored either way round
            if (haversine_m(ux, uy, *geom[0])
                    > haversine_m(ux, uy, *geom[-1])):
                geom = geom[::-1]
            pts.extend([round(g[0], 6), round(g[1], 6)] for g in geom)
        pts.append([b[0], b[1]])
        return pts

    def nearest_name(self, lat: float, lon: float, max_m: float = 250.0) -> str:
        """Name of the closest named road node within max_m, else ''."""
        best, best_d = "", max_m
        for n, nm in self._names.items():
            d = haversine_m(lat, lon, *self.nodes[n])
            if d < best_d:
                best, best_d = nm, d
        return best

    def named_places(self, min_len_m: float = 150.0) -> list[dict]:
        """One searchable point per named road: the road's own node
        closest to the middle of that road."""
        nodes_of: dict[str, set[str]] = defaultdict(set)
        length_of: dict[str, float] = defaultdict(float)
        for e in self.edges:
            nm = e["name"]
            if nm and not nm.startswith("["):
                nodes_of[nm].update((e["u"], e["v"]))
                length_of[nm] += e["len"] / 2.0     # edges run both ways
        out = []
        for nm, ns in nodes_of.items():
            if length_of[nm] < min_len_m:
                continue
            pts = [self.nodes[n] for n in ns]
            c = (sum(p[0] for p in pts) / len(pts),
                 sum(p[1] for p in pts) / len(pts))
            mid = min(pts, key=lambda p: haversine_m(*c, *p))
            out.append({"name": nm, "lat": mid[0], "lon": mid[1],
                        "kind": "road"})
        return sorted(out, key=lambda d: d["name"])


def subset_from_major(graph, pts: list[tuple[float, float]],
                      buffer_m: float = 700.0) -> RoadSubset:
    """A RoadSubset covering a band `buffer_m` either side of a path,
    cut from the city-wide major-road graph (no graphml needed)."""
    import math
    step = max(1, len(pts) // 400)
    samp = pts[::step] + [pts[-1]]
    cell = 0.002                                   # ~220 m
    reach = int(buffer_m / 220.0) + 1
    cells = set()
    for la, lo in samp:
        cx, cy = int(la / cell), int(lo / cell)
        for dx in range(-reach, reach + 1):
            for dy in range(-reach, reach + 1):
                cells.add((cx + dx, cy + dy))
    keep = {i for i, (la, lo) in enumerate(graph.nodes)
            if (int(la / cell), int(lo / cell)) in cells}
    hw = ["trunk", "primary", "secondary", "tertiary"]
    edges, used = [], set()
    for u, v, ln, cls, ni, g in graph.edges:
        if u in keep and v in keep:
            e = {"u": str(u), "v": str(v), "len": float(ln), "hw": hw[cls],
                 "name": graph.names[ni]}
            if g:
                e["pts"] = [[round(a, 6), round(b, 6)] for a, b in g]
            edges.append(e)
            used.update((u, v))
    nodes = {str(i): [graph.nodes[i][0], graph.nodes[i][1]] for i in used}
    las = [graph.nodes[i][0] for i in used]
    los = [graph.nodes[i][1] for i in used]
    return RoadSubset(raw={"bbox": [min(las), max(las), min(los), max(los)],
                           "nodes": nodes, "edges": edges})
