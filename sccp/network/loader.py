"""Network + signal inventory loading.

Two tiers:
  * Lightweight (no heavy deps): parse the OSM traffic-signal GeoJSON
    export into a SignalInventory; build corridors from ordered signal
    chains using haversine distances. Good enough for control-plane
    development and the demo.
  * Full (requires osmnx): snap the inventory to the road graph and
    measure along-road distances -- use on your workstation where the
    132 MB graphml lives. Functions are provided but import osmnx
    lazily.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from ..models.corridor import Corridor, CorridorJunction


@dataclass
class SignalPoint:
    osm_id: str
    lat: float
    lon: float
    name: str = ""
    tags: dict = field(default_factory=dict)


@dataclass
class SignalInventory:
    signals: list[SignalPoint]

    def __len__(self) -> int:
        return len(self.signals)

    def named(self) -> list[SignalPoint]:
        return [s for s in self.signals if s.name]

    def nearest(self, lat: float, lon: float) -> SignalPoint:
        return min(self.signals,
                   key=lambda s: haversine_m(lat, lon, s.lat, s.lon))


def haversine_m(lat1, lon1, lat2, lon2) -> float:
    R = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * R * math.asin(math.sqrt(a))


def load_signals_geojson(path: str | Path) -> SignalInventory:
    gj = json.loads(Path(path).read_text(encoding="utf-8"))
    out = []
    for ft in gj.get("features", []):
        if ft.get("geometry", {}).get("type") != "Point":
            continue
        props = ft.get("properties", {})
        lon, lat = ft["geometry"]["coordinates"][:2]
        out.append(SignalPoint(
            osm_id=props.get("@id", ft.get("id", "")),
            lat=lat, lon=lon,
            name=props.get("name", ""),
            tags={k: v for k, v in props.items() if k != "@id"},
        ))
    return SignalInventory(out)


def corridor_from_points(corridor_id: str, name: str,
                         points: list[tuple[float, float]],
                         inventory: SignalInventory,
                         coordinated_stage_id: str = "S1",
                         lanes: int = 2,
                         detour_factor: float = 1.25) -> Corridor:
    """Build a Corridor by snapping ordered waypoints to the nearest
    real signals. Haversine * detour_factor approximates along-road
    distance; replace with graph shortest-path distances via
    `along_road_distances` on a machine with osmnx + the graphml."""
    juncs: list[CorridorJunction] = []
    cum = 0.0
    prev: Optional[SignalPoint] = None
    for lat, lon in points:
        sig = inventory.nearest(lat, lon)
        if prev is not None:
            cum += haversine_m(prev.lat, prev.lon, sig.lat, sig.lon) * detour_factor
        juncs.append(CorridorJunction(
            junction_id=sig.osm_id, name=sig.name or sig.osm_id,
            lat=sig.lat, lon=sig.lon,
            dist_from_start_m=round(cum, 1),
            coordinated_stage_id=coordinated_stage_id))
        prev = sig
    return Corridor(id=corridor_id, name=name, junctions=juncs, lanes=lanes)


# ---------------------------------------------------------------------- #
# Full-fat tier (osmnx): run where the graphml lives.                     #
# ---------------------------------------------------------------------- #
def along_road_distances(graphml_path: str | Path,
                         points: list[tuple[float, float]]) -> list[float]:
    """Cumulative along-road distances between ordered waypoints, using
    shortest paths on the real graph. Requires osmnx + networkx."""
    import networkx as nx  # lazy
    import osmnx as ox     # lazy

    G = ox.load_graphml(str(graphml_path))
    nodes = [ox.distance.nearest_nodes(G, X=lon, Y=lat) for lat, lon in points]
    dists, cum = [0.0], 0.0
    for a, b in zip(nodes, nodes[1:]):
        cum += nx.shortest_path_length(G, a, b, weight="length")
        dists.append(cum)
    return dists
