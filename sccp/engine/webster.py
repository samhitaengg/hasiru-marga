"""Webster's method: optimum cycle and green splits from observed flows.

Classic delay-minimizing fixed-time design (Webster 1958), still the
backbone of IRC-style signal design and the right *starting* plan that
adaptive logic then perturbs.

    C0 = (1.5 L + 5) / (1 - Y)

where L = total lost time per cycle and Y = sum of critical flow
ratios y_i = q_i / s_i over stages. Greens are split in proportion
to y_i. We clamp to the SafetyEnvelope and re-normalize.
"""
from __future__ import annotations

from dataclasses import dataclass

from ..models.plan import Movement, Stage, TimingPlan
from ..models.safety import ConflictMatrix, SafetyEnvelope


@dataclass
class StageDemand:
    """Critical demand for one stage: the worst movement it serves."""
    stage_id: str
    movement_ids: list[str]
    flow_pcu_hr: float          # critical (highest) approach flow
    saturation_pcu_hr: float    # for that movement (lanes * per-lane sat)
    amber_s: float = 3.0
    all_red_s: float = 1.0

    @property
    def y(self) -> float:
        return self.flow_pcu_hr / self.saturation_pcu_hr


def webster_plan(junction_id: str,
                 movements: list[Movement],
                 demands: list[StageDemand],
                 safety: SafetyEnvelope | None = None,
                 conflicts: ConflictMatrix | None = None,
                 startup_lost_s_per_stage: float = 2.0,
                 name: str = "") -> TimingPlan:
    safety = safety or SafetyEnvelope()

    Y = sum(d.y for d in demands)
    if Y >= 0.95:
        # Oversaturated: Webster's formula explodes. Pin to max cycle --
        # the honest answer is "this junction needs more capacity, not
        # cleverer timing"; flag it for the warrant/infra report.
        cycle = safety.max_cycle_s
        oversaturated = True
    else:
        L = sum(d.amber_s + d.all_red_s + startup_lost_s_per_stage
                for d in demands)
        cycle = (1.5 * L + 5.0) / (1.0 - Y)
        cycle = min(max(cycle, 30.0), safety.max_cycle_s)
        oversaturated = False

    intergreen_total = sum(d.amber_s + d.all_red_s for d in demands)
    effective_green_total = cycle - intergreen_total

    # Split effective green in proportion to y, then clamp + renormalize.
    greens = [effective_green_total * (d.y / Y if Y > 0 else 1 / len(demands))
              for d in demands]
    greens = [max(g, safety.min_green_s) for g in greens]
    scale = effective_green_total / sum(greens)
    greens = [g * scale for g in greens]
    # A junction whose min-greens don't fit the cycle needs a longer
    # cycle, not shaved minimums:
    if any(g < safety.min_green_s - 1e-6 for g in greens):
        deficit_cycle = (sum(max(g, safety.min_green_s) for g in greens)
                         + intergreen_total)
        cycle = min(deficit_cycle, safety.max_cycle_s)
        effective_green_total = cycle - intergreen_total
        greens = [max(effective_green_total * (d.y / Y), safety.min_green_s)
                  for d in demands]

    stages = [Stage(id=d.stage_id, movement_ids=d.movement_ids,
                    green_s=round(g, 1), amber_s=d.amber_s,
                    all_red_s=d.all_red_s)
              for d, g in zip(demands, greens)]
    cycle = round(sum(s.duration_s for s in stages), 1)

    plan = TimingPlan(junction_id=junction_id, name=name or
                      ("WEBSTER-OVERSAT" if oversaturated else "WEBSTER"),
                      movements=movements, stages=stages, cycle_s=cycle,
                      safety=safety, conflicts=conflicts)
    return plan
