"""Define a corridor by pointing at two places.

An operator gives a start and an end. This module routes between them
on the real major-road graph, finds the signals that lie on that path,
and says what is awkward about each one (a turn, a pedestrian crossing,
a long gap), so the operator knows what a green corridor would really
ask of the road before approving anything.

    graph = MajorGraph.load()
    route = graph.route(start, end)
    rsig  = signals_along(route, SignalIndex.load())
    corridor = corridor_from_route("MAJ-KRP", "Majestic to KR Puram", route, rsig)

Data comes from tools/build_network_data.py (roads.json.gz and
signals.json inside a city pack). Nothing here needs the 132 MB graphml.
"""
from __future__ import annotations

import bisect
import collections
import gzip
import heapq
import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from ..models.corridor import Corridor, CorridorJunction
from ..city import get_city
from .loader import haversine_m

HW_NAMES = ["trunk", "primary", "secondary", "tertiary"]


def _bearing(a: tuple[float, float], b: tuple[float, float]) -> float:
    la1, la2 = math.radians(a[0]), math.radians(b[0])
    dl = math.radians(b[1] - a[1])
    y = math.sin(dl) * math.cos(la2)
    x = math.cos(la1) * math.sin(la2) - math.sin(la1) * math.cos(la2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def _delta(b_in: float, b_out: float) -> float:
    """Signed change of heading in (-180, 180]; positive = right turn."""
    return (b_out - b_in + 540.0) % 360.0 - 180.0


# ---------------------------------------------------------------------- #
@dataclass
class RoutePath:
    pts: list[tuple[float, float]]
    cum: list[float]
    road: list[str]                    # road name of each segment
    _grid: dict = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        g = collections.defaultdict(list)
        for i, (la, lo) in enumerate(self.pts):
            g[(int(la * 1000), int(lo * 1000))].append(i)
        self._grid = g

    @property
    def length_m(self) -> float:
        return self.cum[-1]

    def _seg(self, d: float) -> int:
        i = bisect.bisect_right(self.cum, d) - 1
        return max(0, min(len(self.pts) - 2, i))

    def point_at(self, d: float) -> tuple[float, float]:
        d = max(0.0, min(self.length_m, d))
        i = self._seg(d)
        seg = self.cum[i + 1] - self.cum[i]
        u = 0.0 if seg <= 0 else (d - self.cum[i]) / seg
        a, b = self.pts[i], self.pts[i + 1]
        return (a[0] + (b[0] - a[0]) * u, a[1] + (b[1] - a[1]) * u)

    def road_at(self, d: float) -> str:
        return self.road[self._seg(d)]

    def heading_change(self, d: float, span_m: float = 70.0) -> float:
        a = self.point_at(d - span_m)
        m = self.point_at(d)
        b = self.point_at(d + span_m)
        if haversine_m(*a, *m) < 15 or haversine_m(*m, *b) < 15:
            return 0.0
        return _delta(_bearing(a, m), _bearing(m, b))

    def nearest(self, lat: float, lon: float
                ) -> tuple[float, float, tuple[float, float]]:
        """Nearest point anywhere on the path: (along_m, off_m, (lat, lon))."""
        hit = self.project(lat, lon, 150.0)
        if hit is None:                     # far away: scan every segment
            hit = self.project(lat, lon, 1e9, brute=True)
        along, off = hit
        return along, off, self.point_at(along)

    def project(self, lat: float, lon: float,
                max_m: float = 60.0, brute: bool = False) -> Optional[tuple[float, float]]:
        """(along_m, off_m) of the nearest point on the path, or None if
        nothing is within max_m."""
        kx = 111_320.0 * math.cos(math.radians(lat))
        best: Optional[tuple[float, float]] = None
        cx, cy = int(lat * 1000), int(lon * 1000)
        cand: set[int] = set()
        if brute:
            cand = set(range(len(self.pts) - 1))
        for dx in () if brute else (-1, 0, 1):
            for dy in (-1, 0, 1):
                for i in self._grid.get((cx + dx, cy + dy), ()):
                    cand.update((i - 1, i))
        for i in cand:
            if i < 0 or i >= len(self.pts) - 1:
                continue
            a, b = self.pts[i], self.pts[i + 1]
            ax, ay = (a[1] - lon) * kx, (a[0] - lat) * 111_320.0
            bx, by = (b[1] - lon) * kx, (b[0] - lat) * 111_320.0
            dx, dy = bx - ax, by - ay
            s2 = dx * dx + dy * dy
            f = 0.0 if s2 == 0 else max(0.0, min(1.0, -(ax * dx + ay * dy) / s2))
            off = math.hypot(ax + f * dx, ay + f * dy)
            if off <= max_m and (best is None or off < best[1]):
                best = (self.cum[i] + f * (self.cum[i + 1] - self.cum[i]), off)
        return best


class MajorGraph:
    _cache: dict = {}

    def __init__(self, raw: dict) -> None:
        self.nodes: list[tuple[float, float]] = [tuple(n) for n in raw["nodes"]]
        self.names: list[str] = raw["names"]
        self.edges = raw["edges"]            # [u, v, len, class, name, pts|0]
        self.adj: list[list[tuple[int, float, int]]] = [[] for _ in self.nodes]
        for i, e in enumerate(self.edges):
            self.adj[e[0]].append((e[1], float(e[2]), i))
        g = collections.defaultdict(list)
        for i, (la, lo) in enumerate(self.nodes):
            g[(int(la * 500), int(lo * 500))].append(i)
        self._grid = g

    @classmethod
    def load(cls, path: Optional[Path] = None) -> "MajorGraph":
        city = get_city()
        p = Path(path) if path else city.path(city.data.roads)
        if p not in cls._cache:
            if not p.is_file():
                raise FileNotFoundError(
                    f"road graph {p} not found. Build it with "
                    "python tools/new_city.py (see docs/OPERATOR_GUIDE.md)")
            with gzip.open(p, "rt", encoding="utf-8") as f:
                cls._cache[p] = cls(json.load(f))
        return cls._cache[p]

    def nearest_node(self, lat: float, lon: float,
                     max_m: float = 800.0) -> Optional[int]:
        best, bd = None, max_m
        cx, cy = int(lat * 500), int(lon * 500)
        for r in (1, 2, 3):
            for dx in range(-r, r + 1):
                for dy in range(-r, r + 1):
                    for k in self._grid.get((cx + dx, cy + dy), ()):
                        d = haversine_m(lat, lon, *self.nodes[k])
                        if d < bd:
                            best, bd = k, d
            if best is not None:
                break
        return best

    def route(self, a: tuple[float, float],
              b: tuple[float, float]) -> Optional[RoutePath]:
        s, t = self.nearest_node(*a), self.nearest_node(*b)
        if s is None or t is None or s == t:
            return None
        dist, prev, pq = {s: 0.0}, {}, [(0.0, s)]
        while pq:
            d, u = heapq.heappop(pq)
            if u == t:
                break
            if d > dist.get(u, 1e18):
                continue
            for v, ln, i in self.adj[u]:
                nd = d + ln
                if nd < dist.get(v, 1e18):
                    dist[v], prev[v] = nd, (u, i)
                    heapq.heappush(pq, (nd, v))
        if t not in dist:
            return None
        hops, n = [], t
        while n != s:
            u, i = prev[n]
            hops.append((u, n, i))
            n = u
        hops.reverse()
        pts: list[tuple[float, float]] = [self.nodes[hops[0][0]]]
        road: list[str] = []
        for u, v, i in hops:
            e = self.edges[i]
            geom = e[5] or [list(self.nodes[u]), list(self.nodes[v])]
            ux, uy = self.nodes[u]
            if (haversine_m(ux, uy, *geom[0])
                    > haversine_m(ux, uy, *geom[-1])):
                geom = geom[::-1]
            for g in geom[1:] if pts[-1] == tuple(geom[0]) else geom:
                pts.append((g[0], g[1]))
                road.append(self.names[e[4]])
        # drop zero-length steps
        keep_p, keep_r, cum = [pts[0]], [], [0.0]
        for p, r in zip(pts[1:], road):
            d = haversine_m(*keep_p[-1], *p)
            if d < 0.5:
                continue
            keep_p.append(p)
            keep_r.append(r)
            cum.append(cum[-1] + d)
        return RoutePath(keep_p, cum, keep_r)

    # -- the city-wide base map ----------------------------------------- #
    def map_edges(self, bbox: Optional[tuple] = None,
                  max_class: int = 3) -> list[dict]:
        out = []
        for u, v, ln, cls, ni, pts in self.edges:
            if cls > max_class:
                continue
            if v < u and any(w == u for w, _, _ in self.adj[v]):
                continue                     # draw each two-way road once
            a, b = self.nodes[u], self.nodes[v]
            if bbox and not (bbox[0] <= a[0] <= bbox[1]
                             and bbox[2] <= a[1] <= bbox[3]
                             or bbox[0] <= b[0] <= bbox[1]
                             and bbox[2] <= b[1] <= bbox[3]):
                continue
            out.append({"c": cls, "p": [list(a), *([list(x) for x in pts[1:-1]]
                                                   if pts else []), list(b)]})
        return out


# ---------------------------------------------------------------------- #
@dataclass
class SignalRec:
    id: str
    lat: float
    lon: float
    name: str
    crossing: bool
    roads: list[str]


class SignalIndex:
    _cache: dict = {}

    def __init__(self, recs: list[SignalRec]) -> None:
        self.recs = recs
        g = collections.defaultdict(list)
        for r in recs:
            g[(int(r.lat * 1000), int(r.lon * 1000))].append(r)
        self._grid = g

    @classmethod
    def load(cls, path: Optional[Path] = None) -> "SignalIndex":
        city = get_city()
        p = Path(path) if path else city.path(city.data.signals)
        if p not in cls._cache:
            if not p.is_file():
                raise FileNotFoundError(
                    f"signal list {p} not found. Build it with "
                    "python tools/new_city.py (see docs/OPERATOR_GUIDE.md)")
            raw = json.loads(p.read_text(encoding="utf-8"))
            cls._cache[p] = cls([SignalRec(r["id"], r["lat"], r["lon"],
                                           r["name"], r["crossing"], r["roads"])
                                 for r in raw])
        return cls._cache[p]

    def near(self, lat: float, lon: float) -> list[SignalRec]:
        cx, cy = int(lat * 1000), int(lon * 1000)
        return [r for dx in (-1, 0, 1) for dy in (-1, 0, 1)
                for r in self._grid.get((cx + dx, cy + dy), ())]


@dataclass
class RouteSignal:
    id: str
    name: str
    lat: float
    lon: float
    along_m: float
    crossing: bool
    road_in: str
    road_out: str
    turn: str                  # through | bend | left | right
    turn_deg: float
    gap_m: float               # from the previous signal on the route
    flags: list[str]

    def as_dict(self) -> dict:
        return self.__dict__.copy()


def signals_along(route: RoutePath, index: SignalIndex,
                  snap_m: float = 30.0, merge_m: float = 45.0
                  ) -> list[RouteSignal]:
    hits: list[tuple[float, float, SignalRec]] = []
    seen: set[str] = set()
    for i in range(len(route.pts)):
        for r in index.near(*route.pts[i]):
            if r.id in seen:
                continue
            seen.add(r.id)
            pr = route.project(r.lat, r.lon, snap_m)
            if pr:
                hits.append((pr[0], pr[1], r))
    hits.sort(key=lambda h: h[0])
    merged: list[tuple[float, float, SignalRec]] = []
    for h in hits:                               # paired heads of one junction
        if merged and h[0] - merged[-1][0] < merge_m:
            if merged[-1][2].crossing and not h[2].crossing:
                merged[-1] = h
            continue
        merged.append(h)
    out: list[RouteSignal] = []
    prev = 0.0
    for k, (d, _off, r) in enumerate(merged):
        delta = route.heading_change(d)
        turn = ("through" if abs(delta) < 25 else "bend" if abs(delta) < 60
                else "right" if delta > 0 else "left")
        r_in = route.road_at(max(0.0, d - 40.0))
        r_out = route.road_at(min(route.length_m - 1.0, d + 40.0))
        on_route = {route.road_at(min(max(0.0, d + o), route.length_m - 1.0))
                    for o in (-120, -60, 0, 60, 120)}
        cross = [n for n in r.roads if n not in on_route and n]
        main = r_in or r_out or "road"
        name = cross[0] if cross else f"{main} signal {k + 1}"
        gap = d - prev if k else 0.0
        flags = []
        if r.crossing:
            flags.append("pedestrian crossing: walkers wait the whole window")
        if turn in ("left", "right"):
            flags.append(f"route turns {turn} here: needs a protected "
                         f"{turn}-turn phase held, not a through green")
        elif turn == "bend":
            flags.append("road bends here: check the through movement")
        if r_in and r_out and r_in != r_out and turn == "through":
            flags.append(f"road changes name ({r_in} to {r_out})")
        if k and gap > 1500:
            flags.append(f"long gap ({gap / 1000:.1f} km) since the last signal")
        out.append(RouteSignal(r.id, name, r.lat, r.lon, round(d, 1),
                               r.crossing, r_in, r_out, turn, round(delta),
                               round(gap, 1), flags))
        prev = d
    return out


def corridor_from_route(corridor_id: str, name: str, route: RoutePath,
                        sigs: list[RouteSignal], lanes: int = 2) -> Corridor:
    if len(sigs) < 2:
        raise ValueError("fewer than two signals lie on this path, so there "
                         "is nothing to coordinate")
    # thin the geometry to ~4 m so the client and the projections stay light
    pts, cum = [route.pts[0]], [0.0]
    for p, c in zip(route.pts[1:], route.cum[1:]):
        if c - cum[-1] >= 4.0 or p is route.pts[-1]:
            pts.append(p)
            cum.append(c)
    if cum[-1] != route.cum[-1]:
        pts.append(route.pts[-1])
        cum.append(route.cum[-1])
    return Corridor(
        id=corridor_id, name=name, lanes=lanes,
        junctions=[CorridorJunction(
            junction_id=s.id, name=s.name, lat=s.lat, lon=s.lon,
            dist_from_start_m=s.along_m, coordinated_stage_id="S1")
            for s in sigs],
        path=[(round(a, 6), round(b, 6)) for a, b in pts],
        path_cum_m=[round(c, 1) for c in cum])
