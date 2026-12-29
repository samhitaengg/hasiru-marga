"""Vendor-neutral signal timing plan model.

This is the single contract between the optimization engine and every
hardware adapter. The control plane emits TimingPlan objects; adapters
translate them into vendor commands. The control plane NEVER commands
lamp states directly -- the field controller retains its local safety
kernel (conflict monitor, minimum green, amber/all-red enforcement).

Terminology (aligned with IRC / common ATC usage):
  Movement  -- one signalized traffic movement at a junction
               (e.g. "northbound through", "eastbound right").
  Stage     -- a set of non-conflicting movements that receive green
               simultaneously (UK "stage" / US "phase group").
  TimingPlan-- full cycle definition for one junction: ordered stages,
               green splits, intergreens (amber + all-red), cycle length,
               and an offset relative to a corridor reference clock.
"""
from __future__ import annotations

import hashlib
import json
from datetime import time
from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field, model_validator

from .safety import SafetyEnvelope, ConflictMatrix


class MovementKind(str, Enum):
    THROUGH = "through"
    RIGHT = "right"       # in India (LHT), right turns cross opposing traffic
    LEFT = "left"         # often free / signalized-optional in India
    PEDESTRIAN = "pedestrian"


class Movement(BaseModel):
    """A signalized movement at a junction."""
    id: str = Field(..., description="Stable movement id, e.g. 'NB_TH'")
    approach_bearing_deg: float = Field(..., ge=0, lt=360)
    kind: MovementKind = MovementKind.THROUGH
    lanes: int = Field(1, ge=1)
    saturation_flow_pcu_hr: float = Field(
        1800.0, gt=0,
        description="Saturation flow per lane in PCU/hr. Default 1800 is the "
                    "textbook value; calibrate down (~1500-1650) for "
                    "heterogeneous Indian traffic.",
    )


class Stage(BaseModel):
    """A set of non-conflicting movements served together."""
    id: str
    movement_ids: list[str] = Field(..., min_length=1)
    green_s: float = Field(..., gt=0)
    amber_s: float = Field(3.0, ge=3.0, le=5.0,
                           description="IRC range: 3-5 s")
    all_red_s: float = Field(1.0, ge=1.0,
                             description="Clearance interval, >= 1 s")

    @property
    def intergreen_s(self) -> float:
        return self.amber_s + self.all_red_s

    @property
    def duration_s(self) -> float:
        return self.green_s + self.intergreen_s


class PlanStatus(str, Enum):
    DRAFT = "draft"
    VALIDATED = "validated"
    ACTIVE = "active"
    RETIRED = "retired"


class TimingPlan(BaseModel):
    """Complete cycle definition for one junction.

    Validation here is the *control-plane* gate. It is intentionally
    redundant with the field controller's own safety kernel: defence in
    depth. A plan that fails validation must never leave this process.
    """
    junction_id: str
    name: str = ""
    movements: list[Movement]
    stages: list[Stage]
    cycle_s: float = Field(..., gt=0, le=300)
    offset_s: float = Field(0.0, ge=0,
                            description="Start-of-cycle offset vs the "
                                        "corridor reference clock, seconds.")
    valid_from: Optional[time] = None
    valid_to: Optional[time] = None
    safety: SafetyEnvelope = SafetyEnvelope()
    conflicts: Optional[ConflictMatrix] = None
    status: PlanStatus = PlanStatus.DRAFT

    # ------------------------------------------------------------------ #
    # Safety validation                                                   #
    # ------------------------------------------------------------------ #
    @model_validator(mode="after")
    def _validate(self) -> "TimingPlan":
        errors: list[str] = []
        movement_ids = {m.id for m in self.movements}
        if len(movement_ids) != len(self.movements):
            errors.append("duplicate movement ids")

        served: set[str] = set()
        for st in self.stages:
            unknown = set(st.movement_ids) - movement_ids
            if unknown:
                errors.append(f"stage {st.id}: unknown movements {sorted(unknown)}")
            served |= set(st.movement_ids)

            if st.green_s < self.safety.min_green_s:
                errors.append(
                    f"stage {st.id}: green {st.green_s}s < minimum "
                    f"{self.safety.min_green_s}s"
                )
            if st.green_s > self.safety.max_green_s:
                errors.append(
                    f"stage {st.id}: green {st.green_s}s > maximum "
                    f"{self.safety.max_green_s}s"
                )
            # Conflicting movements must never share a stage.
            if self.conflicts is not None:
                for a in st.movement_ids:
                    for b in st.movement_ids:
                        if a < b and self.conflicts.conflicts(a, b):
                            errors.append(
                                f"stage {st.id}: conflicting movements "
                                f"'{a}' and '{b}' served together"
                            )

        unserved = movement_ids - served
        if unserved:
            errors.append(f"movements never served: {sorted(unserved)}")

        total = sum(st.duration_s for st in self.stages)
        if abs(total - self.cycle_s) > 0.01:
            errors.append(
                f"stage durations sum to {total:.1f}s but cycle_s is "
                f"{self.cycle_s:.1f}s"
            )

        if self.offset_s >= self.cycle_s and self.cycle_s > 0:
            errors.append("offset_s must be < cycle_s (offsets are modular)")

        if errors:
            raise ValueError("; ".join(errors))
        return self

    # ------------------------------------------------------------------ #
    # Utilities                                                           #
    # ------------------------------------------------------------------ #
    def checksum(self) -> str:
        """Stable content hash -- goes into the audit trail so the exact
        plan pushed to hardware is always reconstructable."""
        payload = self.model_dump(mode="json", exclude={"status"})
        blob = json.dumps(payload, sort_keys=True).encode()
        return hashlib.sha256(blob).hexdigest()[:16]

    def stage_windows(self) -> list[tuple[str, float, float]]:
        """(stage_id, green_start, green_end) within one cycle, seconds
        from start of cycle (offset applied by the caller)."""
        out, t = [], 0.0
        for st in self.stages:
            out.append((st.id, t, t + st.green_s))
            t += st.duration_s
        return out

    def green_at(self, corridor_clock_s: float, stage_id: str) -> bool:
        """Is `stage_id` green at corridor time t? Used by the digital
        twin and by tests -- never by hardware, which runs its own clock."""
        t = (corridor_clock_s - self.offset_s) % self.cycle_s
        for sid, g0, g1 in self.stage_windows():
            if sid == stage_id:
                return g0 <= t < g1
        raise KeyError(stage_id)
