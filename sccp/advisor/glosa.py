"""Speed advice for passing the next signal on green (GLOSA).

Safety rules, in priority order -- these are requirements, not tuning:
  1. Advice never exceeds the speed limit. Ever.
  2. Advice never relies on beating the end of green (guard_s).
  3. No advice is given for a junction that is not running the central
     plan (degraded, flashing, dark): we do not know its timing, so we
     say so instead of guessing.
  4. Advice is advisory. The lamp, the vehicle ahead and the driver's
     judgement always win; the wording must never say "go".
"""
from __future__ import annotations

from typing import Optional

from pydantic import BaseModel

from ..models.plan import TimingPlan
from ..models.safety import DegradedMode
from .signals import next_green_arrival, signal_state

KMPH = 1 / 3.6


class SpeedAdvice(BaseModel):
    junction_id: str
    junction_name: str = ""
    distance_m: float
    signal_state: str                  # green | amber | red | unknown
    seconds_to_change: Optional[float] = None
    action: str                        # hold | ease_off | prepare_to_stop
    #                                    | at_signal | no_advice
    advised_speed_kmph: Optional[float] = None
    arrive_in_s: Optional[float] = None
    expected_wait_s: float = 0.0
    message: str = ""


def advise(distance_m: float, now_s: float, plan: TimingPlan, stage_id: str,
           speed_limit_kmph: float, *,
           junction_name: str = "",
           min_speed_kmph: float = 15.0,
           queue_clear_s: float = 4.0,
           end_guard_s: float = 3.0,
           mode: DegradedMode = DegradedMode.CENTRAL_PLAN) -> SpeedAdvice:
    base = dict(junction_id=plan.junction_id, junction_name=junction_name,
                distance_m=round(distance_m, 1))

    if mode != DegradedMode.CENTRAL_PLAN:
        return SpeedAdvice(
            **base, signal_state="unknown", action="no_advice",
            message="Signal is under local control. No timing advice: "
                    "drive to what you see.")

    state, to_change = signal_state(plan, stage_id, now_s)
    base.update(signal_state=state, seconds_to_change=round(to_change, 1))

    if distance_m < 20.0:
        return SpeedAdvice(**base, action="at_signal",
                           message="At the signal. Follow the lamp.")

    v_max = speed_limit_kmph * KMPH
    v_min = min_speed_kmph * KMPH
    t_fast = now_s + distance_m / v_max        # earliest legal arrival
    t_slow = now_s + distance_m / v_min        # latest sensible arrival
    t_star = next_green_arrival(plan, stage_id, t_fast,
                                lead_s=queue_clear_s, guard_s=end_guard_s)

    if t_star <= t_slow:
        v = distance_m / (t_star - now_s)      # <= v_max by construction
        kmph = min(speed_limit_kmph, v / KMPH)
        if kmph >= 0.93 * speed_limit_kmph:
            return SpeedAdvice(
                **base, action="hold",
                advised_speed_kmph=round(speed_limit_kmph, 0),
                arrive_in_s=round(t_star - now_s, 1),
                message=f"Hold {speed_limit_kmph:.0f} km/h. On course "
                        f"for green.")
        return SpeedAdvice(
            **base, action="ease_off",
            advised_speed_kmph=float(int(kmph)),   # round DOWN: arrive
            arrive_in_s=round(t_star - now_s, 1),  # after green opens
            message=f"Ease to {int(kmph)} km/h. You will roll through "
                    f"as it turns green.")

    wait = t_star - t_fast
    return SpeedAdvice(
        **base, action="prepare_to_stop",
        advised_speed_kmph=None, expected_wait_s=round(wait, 0),
        message=f"Red ahead for about {wait:.0f} s. No speed makes this "
                f"one. Prepare to stop.")
