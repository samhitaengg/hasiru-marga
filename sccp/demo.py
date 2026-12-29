"""The reference deployment: real corridors, wired end to end.

Shared by the SUMO experiments and the commuter app so both run the
SAME corridors, plans and coordination. Nothing here needs SUMO.

Three demo routes, all built from real OSM signals and real road
geometry (find more with the chain search in the README):
  BLR-C1  Murphy Road onto Swamy Vivekananda (Old Madras) Road, 7 signals
          (3 of them are pedestrian crossings, not junctions)
  BLR-C2  Chord Road, 6 signals
  BLR-C3  Hosur Road, 4 signals
Each also carries a DEMO green-corridor hold schedule (concept 1). The
schedules are invented for the demo and say so: no authority has
approved them.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import time
from pathlib import Path
from typing import Optional

from .advisor import DemandProfile, TripAdvisor
from .city import get_city
from .engine import StageDemand, coordinate, size_window, webster_plan
from .models import (ConflictMatrix, Corridor, GreenHold, GreenWindow,
                     Movement, SafetyEnvelope, TimingPlan)
from .network.loader import (corridor_from_points, haversine_m,
                             load_signals_geojson)
from .network.roads import RoadSubset


WAYPOINTS = [(12.98159, 77.62322), (12.98179, 77.62846),
             (12.98168, 77.63117), (12.98255, 77.63473),
             (12.98296, 77.63743), (12.98402, 77.64029),
             (12.98577, 77.64494)]  # 7 real signals, ~300-570 m apart
DESIGN_SPEED_KMPH = 40.0
MAIN_ROADS = {"Murphy Road", "Swamy Vivekananda Road"}


def make_plans(corridor: Corridor, envelope: Optional[SafetyEnvelope] = None,
               main_vph: float = 1400.0, cross_vph: float = 450.0,
               sat_flow: float = 1650.0, lanes: int = 2) -> dict[str, TimingPlan]:
    movements = [Movement(id="NB_TH", approach_bearing_deg=270, lanes=lanes),
                 Movement(id="SB_TH", approach_bearing_deg=90, lanes=lanes),
                 Movement(id="EB_TH", approach_bearing_deg=0),
                 Movement(id="WB_TH", approach_bearing_deg=180)]
    conflicts = ConflictMatrix.standard_crossroads()
    plans = {}
    for j in corridor.junctions:
        plans[j.junction_id] = webster_plan(
            j.junction_id, movements,
            [StageDemand("S1", ["NB_TH", "SB_TH"], main_vph, lanes * sat_flow),
             StageDemand("S2", ["EB_TH", "WB_TH"], cross_vph, sat_flow)],
            safety=envelope or SafetyEnvelope(), conflicts=conflicts)
    # harmonize to one cycle (largest), give slack to the main stage
    common = max(p.cycle_s for p in plans.values())
    for jid, p in plans.items():
        slack = round(common - p.cycle_s, 1)
        if slack:
            p.stages[0].green_s += slack
            plans[jid] = p.model_copy(update={"cycle_s": common})
    return plans


@dataclass
class SiteDef:
    id: str
    name: str
    waypoints: list[tuple[float, float]]
    main_roads: set[str]
    roads_file: str
    # (direction, opening times at the first signal in that direction)
    holds: list[tuple[int, list[time]]] = field(default_factory=list)
    am_vph: float = 2050.0      # PLACEHOLDER demand, see build_site
    pm_vph: float = 1400.0


DEMO_APPROVAL = "DEMO ONLY: no authority has approved this schedule"


def _opens(h: int, m: int) -> list[time]:
    return [time(h + k, m) for k in range(3)]       # three windows, hourly


SITES: dict[str, SiteDef] = {
    "BLR-C1": SiteDef(
        "BLR-C1", "Murphy Rd to Old Madras Rd", WAYPOINTS, MAIN_ROADS,
        "roads_blr_c1.json",
        holds=[(1, _opens(7, 30)), (-1, _opens(17, 30))]),
    "BLR-C2": SiteDef(
        "BLR-C2", "Chord Road",
        [(12.95773, 77.5341), (12.95995, 77.53315), (12.96611, 77.53559),
         (12.96881, 77.53677), (12.97294, 77.53875), (12.97413, 77.54473)],
        {"Chord Road", "Sha Shi Marulayya Road"}, "roads_blr_c2.json",
        holds=[(1, _opens(7, 45)), (-1, _opens(17, 45))],
        am_vph=1900.0, pm_vph=1500.0),
    "BLR-C3": SiteDef(
        "BLR-C3", "Hosur Road",
        [(12.95195, 77.60511), (12.944, 77.60776), (12.93454, 77.61232),
         (12.92975, 77.61503)],
        {"Hosur Road", "Hosur Main Road"}, "roads_blr_c3.json",
        holds=[(1, _opens(7, 15)), (-1, _opens(17, 15))],
        am_vph=2200.0, pm_vph=1700.0),
}


def _name_junctions(corridor: Corridor, roads: RoadSubset,
                    main_roads: set[str] = MAIN_ROADS) -> None:
    """Label each signal with the cross street OSM has at that point."""
    for j in corridor.junctions:
        near: dict[str, float] = {}
        for e in roads.edges:
            nm = e["name"]
            if not nm or nm.startswith("["):
                continue
            for n in (e["u"], e["v"]):
                d = haversine_m(j.lat, j.lon, *roads.nodes[n])
                if d < 45:
                    near[nm] = min(d, near.get(nm, 99.0))
        ranked = sorted(near, key=near.get)
        cross = [n for n in ranked if n not in main_roads]
        if cross:
            j.name = cross[0]
        else:                    # no cross street in the data: say so honestly
            main = (ranked or [j.junction_id])[0]
            j.name = f"{main} signal {corridor.junctions.index(j) + 1}"


def build_corridor(roads: Optional[RoadSubset] = None,
                   site: Optional[SiteDef] = None) -> Corridor:
    site = site or SITES["BLR-C1"]
    inv = load_signals_geojson(get_city().legacy_dir / "signals.geojson")
    corridor = corridor_from_points(
        site.id, site.name, site.waypoints, inv, lanes=2,
        detour_factor=1.05)
    if roads is not None:
        _name_junctions(corridor, roads, site.main_roads)
    return corridor


def build_site(site_id: str = "BLR-C1"):
    """(corridor, plans, window, advisor) for one demo route, coordinated
    in the +1 direction, with its green-corridor holds attached."""
    site = SITES[site_id]
    roads_path = get_city().legacy_dir / site.roads_file
    roads = RoadSubset(roads_path) if roads_path.exists() else None
    corridor = build_corridor(roads, site)
    plans = make_plans(corridor)
    coordinate(corridor, plans, DESIGN_SPEED_KMPH)
    cycle = next(iter(plans.values())).cycle_s
    g = min(s.green_s for p in plans.values() for s in p.stages
            if s.id == "S1")
    # One plan set runs all day in v1, so the wave runs one way all day.
    # Time-of-day plan switching (reverse it for the evening) is next.
    window = size_window(
        corridor,
        GreenWindow(corridor_id=corridor.id, start=time(6, 0),
                    end=time(22, 0), design_speed_kmph=DESIGN_SPEED_KMPH,
                    cycle_s=cycle, direction=1),
        coordinated_green_s=g)
    # PLACEHOLDER demand: peaks set a little above capacity so the
    # planner has a real jam to steer around.
    demand = [DemandProfile.typical_arterial(corridor.id, 1,
                                             am_peak_vph=site.am_vph,
                                             pm_peak_vph=site.pm_vph),
              DemandProfile.typical_arterial(corridor.id, -1,
                                             am_peak_vph=site.pm_vph * 0.85,
                                             pm_peak_vph=site.am_vph * 0.97)]
    envelope = SafetyEnvelope()
    holds = []
    for direction, opens in site.holds:
        h = GreenHold(corridor_id=corridor.id, direction=direction,
                      design_speed_kmph=35.0, length_s=600.0, opens=opens,
                      approved_by=DEMO_APPROVAL)
        h.check(envelope)           # the gate: no approval, no window
        holds.append(h)
    advisor = TripAdvisor([corridor], plans, [window], demand, roads=roads,
                          speed_limit_kmph=DESIGN_SPEED_KMPH, holds=holds)
    return corridor, plans, window, advisor


def build_demo():
    """The first route, as before (SUMO experiments and older tests)."""
    return build_site("BLR-C1")


def build_sites() -> dict:
    """All demo routes: {site_id: (corridor, plans, window, advisor)}."""
    return {sid: build_site(sid) for sid in SITES}
