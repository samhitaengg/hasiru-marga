"""Green-wave coordination: offsets from corridor geometry.

Principle (the inversion that matters): the wave adjusts SIGNALS, not
vehicles. Each junction's offset is set so a vehicle entering the
corridor at the design speed meets the start of green everywhere:

    offset_i = (dist_i / v_design) mod C

All junctions in a coordinated group must share ONE cycle length
(or an integer sub-multiple; we enforce equality here for v1).

`bandwidth_s` reports how wide the usable green band is -- the window
within which a vehicle can enter and still ride the wave. If geometry
makes the two-way bandwidth zero, one-way coordination per peak
direction is the standard answer (in AM, coordinate inbound; PM,
outbound), which is what `direction`-aware planning gives you.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from ..models.corridor import Corridor
from ..models.plan import TimingPlan


@dataclass
class CoordinationResult:
    corridor_id: str
    design_speed_kmph: float
    cycle_s: float
    offsets_s: dict[str, float]           # junction_id -> offset
    bandwidth_s: float                    # usable through-band width
    travel_time_end_to_end_s: float


def coordinate(corridor: Corridor, plans: dict[str, TimingPlan],
               design_speed_kmph: float) -> CoordinationResult:
    """Assign offsets to `plans` (mutating their offset_s) so the
    corridor's coordinated stages form a green wave at design speed."""
    cycles = {p.cycle_s for p in plans.values()}
    if len(cycles) != 1:
        raise ValueError(
            f"coordinated group must share one cycle length, got {cycles}. "
            f"Re-run Webster with a common (largest critical) cycle.")
    cycle = cycles.pop()

    v_mps = design_speed_kmph * 1000.0 / 3600.0
    offsets: dict[str, float] = {}
    band = cycle  # start optimistic; shrink to the tightest green
    for j in corridor.junctions:
        plan = plans[j.junction_id]
        offset = (j.dist_from_start_m / v_mps) % cycle
        # Align start-of-green of the coordinated stage (not start of
        # cycle) with the wave arrival: shift by that stage's position.
        g0 = next(s0 for sid, s0, _ in plan.stage_windows()
                  if sid == j.coordinated_stage_id)
        # Floor (never round up): the coordinated green must open AT OR
        # BEFORE the wave's arrival, or the lead vehicle clips a red.
        plan.offset_s = math.floor(((offset - g0) % cycle) * 10) / 10
        offsets[j.junction_id] = plan.offset_s
        green = next(s.green_s for s in plan.stages
                     if s.id == j.coordinated_stage_id)
        band = min(band, green)

    tt = corridor.length_m / v_mps
    return CoordinationResult(
        corridor_id=corridor.id,
        design_speed_kmph=design_speed_kmph,
        cycle_s=cycle,
        offsets_s=offsets,
        bandwidth_s=round(band, 1),
        travel_time_end_to_end_s=round(tt, 1),
    )
