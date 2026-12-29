"""Green corridor, concept 1: a scheduled HOLD.

For a published window the corridor's through movement is held green at
every signal, each one opening later than the one before by the travel
time between them:

    signal 1   07:30 ------------ 07:40
    signal 2        07:32 ------------ 07:42     (2 min away at design speed)
    signal 3             07:35 ------------ 07:45

A vehicle that enters the corridor anywhere inside the window and holds
the design speed meets green at every signal. Nothing is learned and
nothing is predicted: it is a schedule, which is what makes it
publishable.

A hold is NOT a timing plan. It runs far beyond max_green_s, so it
never goes through the plan gate. It has its own gate (this model +
engine/hold.py):
  * length <= SafetyEnvelope.max_hold_s;
  * windows separated by a recovery gap, so the cross streets can clear
    the queue a hold built before the next one starts;
  * it carries the name of whoever approved it. No approval, no window.
The field controller still owns the lamps: it must keep its conflict
monitor and its own watchdog, and drop out of the hold on any fault.
"""
from __future__ import annotations

from datetime import time

from pydantic import BaseModel, Field, field_validator, model_validator

from .safety import SafetyEnvelope


class GreenHold(BaseModel):
    corridor_id: str
    direction: int = Field(1, description="+1: first junction -> last; "
                                          "-1: the opposite way.")
    design_speed_kmph: float = Field(35.0, gt=5.0, le=60.0)
    length_s: float = Field(600.0, gt=0.0, description="How long the green "
                            "is held at EACH signal (10 min = 600).")
    opens: list[time] = Field(..., min_length=1, description="When each "
                              "window opens at the FIRST signal in the "
                              "direction of travel.")
    recovery_s: float = Field(300.0, ge=0.0, description="Minimum gap "
                              "between the end of one window and the start "
                              "of the next, for cross-street queues to "
                              "clear.")
    approved_by: str = Field("", description="Who authorised this "
                             "schedule. Empty = not publishable.")

    @field_validator("direction")
    @classmethod
    def _dir(cls, v: int) -> int:
        if v not in (-1, 1):
            raise ValueError("direction must be +1 or -1")
        return v

    @model_validator(mode="after")
    def _spacing(self) -> "GreenHold":
        t = self.opens_s
        if t != sorted(t):
            raise ValueError("opens must be in time order")
        for a, b in zip(t, t[1:]):
            if b - a < self.length_s + self.recovery_s:
                raise ValueError(
                    f"windows at {int(a // 3600):02d}:{int(a % 3600 // 60):02d}"
                    f" and {int(b // 3600):02d}:{int(b % 3600 // 60):02d} are "
                    f"closer than the hold plus its recovery gap "
                    f"({(self.length_s + self.recovery_s) / 60:.0f} min)")
        return self

    @property
    def opens_s(self) -> list[float]:
        return [o.hour * 3600.0 + o.minute * 60.0 + o.second for o in self.opens]

    @property
    def approved(self) -> bool:
        return bool(self.approved_by.strip())

    def check(self, envelope: SafetyEnvelope) -> None:
        """Raise ValueError unless this hold may be published."""
        if not self.approved:
            raise ValueError("a green-corridor hold needs an approver "
                             "(approved_by); unapproved holds are never "
                             "published")
        if self.length_s > envelope.max_hold_s:
            raise ValueError(f"hold of {self.length_s:.0f} s exceeds the "
                             f"envelope's max_hold_s "
                             f"({envelope.max_hold_s:.0f} s)")
