"""Signal-timing queries on a TimingPlan, in corridor-clock seconds.

The advisor needs no roadside feed: the control plane already knows
every plan it pushed (cycle, offset, stage windows). That knowledge is
only trustworthy while the junction is actually running the central
plan -- callers must check the junction's DegradedMode first.
"""
from __future__ import annotations

from ..models.plan import TimingPlan


def stage_green(plan: TimingPlan, stage_id: str) -> tuple[float, float]:
    for sid, g0, g1 in plan.stage_windows():
        if sid == stage_id:
            return g0, g1
    raise KeyError(stage_id)


def phase(plan: TimingPlan, t_s: float) -> float:
    return (t_s - plan.offset_s) % plan.cycle_s


def signal_state(plan: TimingPlan, stage_id: str,
                 t_s: float) -> tuple[str, float]:
    """('green'|'amber'|'red', seconds until the state changes)."""
    g0, g1 = stage_green(plan, stage_id)
    amber = next(s.amber_s for s in plan.stages if s.id == stage_id)
    ph = phase(plan, t_s)
    if g0 <= ph < g1:
        return "green", g1 - ph
    if g1 <= ph < g1 + amber:
        return "amber", g1 + amber - ph
    wait = (g0 - ph) % plan.cycle_s
    return "red", wait


def next_green_arrival(plan: TimingPlan, stage_id: str, t_earliest_s: float,
                       lead_s: float = 0.0, guard_s: float = 0.0) -> float:
    """Earliest time >= t_earliest at which a vehicle may arrive at the
    stop line and pass on green.

    lead_s  -- skip the first seconds of green (standing queue is still
               discharging; arriving then means braking behind it).
    guard_s -- skip the last seconds of green. This is the
               no-amber-chasing rule: we never advise an arrival that
               only works if the driver beats the change.
    """
    g0, g1 = stage_green(plan, stage_id)
    lo, hi = g0 + lead_s, g1 - guard_s
    if hi - lo < 1.0:                 # margins ate the green: keep 1 s
        mid = (g0 + g1) / 2
        lo, hi = mid - 0.5, mid + 0.5
    ph = phase(plan, t_earliest_s)
    if lo <= ph < hi:
        return t_earliest_s
    if ph < lo:
        return t_earliest_s + (lo - ph)
    return t_earliest_s + (plan.cycle_s - ph) + lo
