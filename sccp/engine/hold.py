"""Window arithmetic for green-corridor holds (concept 1).

Everything is derived from one schedule (GreenHold) and the corridor
geometry, so the app, the advisor and a future field adapter all see
the same numbers.
"""
from __future__ import annotations

from typing import Optional

from ..models.corridor import Corridor
from ..models.hold import GreenHold
from ..models.plan import TimingPlan

KMPH = 1 / 3.6


def _first_dist(corridor: Corridor, hold: GreenHold) -> float:
    js = corridor.junctions
    return js[0].dist_from_start_m if hold.direction > 0 else js[-1].dist_from_start_m


def offset_s(corridor: Corridor, hold: GreenHold, dist_m: float) -> float:
    """Seconds after the first signal's opening that the window reaches
    `dist_m` (a point anywhere along the corridor), at design speed."""
    d = (dist_m - _first_dist(corridor, hold)) * hold.direction
    return d / (hold.design_speed_kmph * KMPH)


def windows_at(corridor: Corridor, hold: GreenHold,
               dist_m: float) -> list[tuple[float, float]]:
    """The day's windows at a position: (opens, closes) seconds since
    midnight. At a signal this is the lamp schedule; between signals it
    is the 'virtual' window a vehicle there is riding."""
    off = offset_s(corridor, hold, dist_m)
    return [(o + off, o + off + hold.length_s) for o in hold.opens_s]


def junction_windows(corridor: Corridor,
                     hold: GreenHold) -> dict[str, list[tuple[float, float]]]:
    return {j.junction_id: windows_at(corridor, hold, j.dist_from_start_m)
            for j in corridor.junctions}


def cost(corridor: Corridor, plans: dict[str, TimingPlan], hold: GreenHold,
         cross_demand_vph: float = 450.0,
         cross_sat_vph: float = 1650.0) -> dict:
    """What a hold costs the cross streets, per window. The through
    direction gets continuous green; the cross approach waits the whole
    window. Placeholder cross demand (450 veh/h per approach pair) --
    replace with counts. Queue = demand x wait; it clears at
    (saturation - demand)."""
    rows = []
    for j in corridor.junctions:
        p = plans[j.junction_id]
        main = next(s for s in p.stages if s.id == j.coordinated_stage_id)
        normal_red = max(0.0, p.cycle_s - main.green_s)
        wait = hold.length_s + normal_red
        queue = cross_demand_vph * wait / 3600.0
        clear = queue / max(1e-6, (cross_sat_vph - cross_demand_vph) / 3600.0)
        rows.append({"junction_id": j.junction_id, "name": j.name,
                     "cross_wait_s": round(wait), "cross_queue_veh": round(queue),
                     "clear_s": round(clear)})
    return {"windows_per_day": len(hold.opens),
            "worst_cross_wait_s": max(r["cross_wait_s"] for r in rows),
            "worst_cross_queue_veh": max(r["cross_queue_veh"] for r in rows),
            "worst_clear_s": max(r["clear_s"] for r in rows),
            "junctions": rows,
            "assumption": f"cross demand {cross_demand_vph:.0f} veh/h is a "
                          f"placeholder, not a count"}


def speed_band(length_s: float, x_s: float, reach_m: float,
               design_kmph: float, limit_kmph: float, guard_s: float = 5.0,
               floor_kmph: float = 15.0) -> tuple[float, float]:
    """Speeds (km/h) that still meet green at every signal up to
    `reach_m` ahead, for a vehicle that entered `x_s` seconds after the
    window opened there. Arrival at a signal at distance D after
    entering is x + D/u, which must sit inside [guard, length - guard]
    -- solved for u at the farthest signal."""
    v = design_kmph * KMPH
    x = min(max(x_s, guard_s), length_s - guard_s)
    L = max(reach_m, 1.0)
    inv_hi = 1 / v - (x - guard_s) / L
    hi = limit_kmph if inv_hi <= 1e-9 else min(limit_kmph, 1 / inv_hi / KMPH)
    lo = 1 / (1 / v + (length_s - guard_s - x) / L) / KMPH
    return max(floor_kmph, lo), max(floor_kmph, hi)


def next_window(corridor: Corridor, hold: GreenHold, dist_m: float,
                after_s: float) -> Optional[tuple[float, float]]:
    for o, c in windows_at(corridor, hold, dist_m):
        if c > after_s:
            return o, c
    return None
