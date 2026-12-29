"""Turn two clicked points into a corridor the console can manage."""
from __future__ import annotations

from datetime import time
from typing import Optional

from ..advisor import DemandProfile, TripAdvisor
from ..city import get_city
from ..demo import make_plans
from ..engine import coordinate, size_window
from ..models import GreenWindow, SafetyEnvelope
from ..network.pathbuilder import (MajorGraph, SignalIndex, corridor_from_route,
                                   signals_along)
from ..network.roads import subset_from_major
from .store import Record, StoreError

def demo_paths() -> dict:
    """The active city pack's demo paths: id -> (name, start, end, (h, m))."""
    out = {}
    for d in get_city().demo_paths:
        h, m = (int(x) for x in d.first_open.split(":"))
        out[d.id] = (d.name, (d.start.lat, d.start.lon),
                     (d.end.lat, d.end.lon), (h, m))
    return out


def __getattr__(name):                       # DEMO_PATHS stays importable
    if name == "DEMO_PATHS":
        return demo_paths()
    raise AttributeError(name)


def build_record(rid: str, name: str, start: tuple[float, float],
                 end: tuple[float, float], author: str,
                 graph: Optional[MajorGraph] = None,
                 index: Optional[SignalIndex] = None) -> Record:
    graph = graph or MajorGraph.load()
    index = index or SignalIndex.load()
    route = graph.route(start, end)
    if route is None:
        raise StoreError("no drivable route between those points on the "
                         "major-road map (the map covers central Bengaluru)")
    if route.length_m < 1500:
        raise StoreError(f"that path is only {route.length_m / 1000:.1f} km; "
                         "pick points further apart")
    sigs = signals_along(route, index)
    if len(sigs) < 2:
        raise StoreError("fewer than two signals lie on that path, so there "
                         "is nothing to coordinate")
    c = corridor_from_route(rid, name, route, sigs)
    city = get_city()
    tr = city.traffic
    plans = make_plans(c, city.envelope(), tr.plan_main_vph, tr.plan_cross_vph,
                       tr.saturation_flow_pcu_hr_lane, tr.lanes_default)
    coordinate(c, plans, tr.design_speed_kmph)
    return Record(id=rid, name=name, author=author, corridor=c, plans=plans,
                  signals=sigs, start=start, end=end)


def advisor_for(rec: Record, graph: Optional[MajorGraph] = None) -> TripAdvisor:
    """The commuter-side advisor for a published corridor."""
    graph = graph or MajorGraph.load()
    c = rec.corridor
    tr = get_city().traffic
    roads = subset_from_major(graph, [tuple(p) for p in c.path])
    cycle = next(iter(rec.plans.values())).cycle_s
    g = min(s.green_s for p in rec.plans.values() for s in p.stages
            if s.id == "S1")
    window = size_window(
        c, GreenWindow(corridor_id=c.id, start=time(6, 0), end=time(22, 0),
                       design_speed_kmph=tr.design_speed_kmph, cycle_s=cycle,
                       direction=1), coordinated_green_s=g)
    demand = [DemandProfile.typical_arterial(c.id, 1, am_peak_vph=tr.am_peak_vph,
                                             pm_peak_vph=tr.pm_peak_vph),
              DemandProfile.typical_arterial(c.id, -1, am_peak_vph=tr.pm_peak_vph * 0.85,
                                             pm_peak_vph=tr.am_peak_vph * 0.97)]
    return TripAdvisor([c], rec.plans, [window], demand, roads=roads,
                       speed_limit_kmph=tr.design_speed_kmph,
                       holds=list(rec.schedule))


def seed_demo(store, graph=None, index=None, published: bool = False,
              approver: str = "") -> None:
    """Four drafted + previewed corridors. AM windows go the way the first
    signal opens (direction +1), PM the other way. Invented schedules."""
    graph = graph or MajorGraph.load()
    index = index or SignalIndex.load()
    for rid, (name, a, b, (h, m)) in demo_paths().items():
        rec = build_record(rid, name, a, b, "demo seed", graph, index)
        rec.demo = True
        store.add(rec)
        store.set_schedule(rid, "demo seed", 1,
                           [time(h + k, m) for k in range(3)])
        store.set_schedule(rid, "demo seed", -1,
                           [time(17 + k, m) for k in range(3)])
        store.preview(rid, "demo seed")
        if published:
            store.approve(rid, approver or "DEMO ONLY: not a real approver")
            store.publish(rid, "demo seed")
