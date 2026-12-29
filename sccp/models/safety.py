"""Safety invariants for signal timing.

Two layers of defence:
  1. The field controller's own safety kernel (conflict monitor,
     min-green enforcement, watchdog fallback). We do not implement
     that here -- we *require* it of any adapter (see hal/base.py).
  2. This module: the control-plane gate. No plan violating these
     constraints is ever emitted, so the field kernel is a backstop,
     not the first line.

Values default to IRC-consistent figures; make them per-junction
where surveys justify it.
"""
from __future__ import annotations

from enum import IntEnum

from pydantic import BaseModel, Field


class SafetyEnvelope(BaseModel):
    """Per-junction bounds every plan must respect."""
    min_green_s: float = Field(7.0, ge=5.0,
                               description="Minimum green per stage. 7 s "
                                           "covers startup lost time + one "
                                           "queued vehicle discharging.")
    max_green_s: float = Field(120.0, le=180.0)
    min_amber_s: float = Field(3.0, ge=3.0)
    min_all_red_s: float = Field(1.0, ge=1.0)
    max_cycle_s: float = Field(180.0, le=300.0,
                               description="Cycles beyond ~180 s breed "
                                           "red-light violation in practice.")
    max_hold_s: float = Field(
        900.0, gt=0, le=1800.0,
        description="Longest a corridor green may be HELD (scheduled "
                    "green-corridor window). Far above max_green_s on "
                    "purpose: a hold is not a timing plan, needs explicit "
                    "approval, and starves the cross street while it runs.")
    pedestrian_min_green_s: float = Field(
        12.0, description="If a pedestrian movement exists, its stage "
                          "green must cover crossing time at 1.2 m/s.")


class ConflictMatrix(BaseModel):
    """Symmetric matrix of movement pairs that must never be green
    together. This is the digital form of the junction's conflict
    monitor card -- it should be produced from junction geometry and
    signed off, not inferred at runtime."""
    pairs: set[tuple[str, str]] = Field(default_factory=set)

    @staticmethod
    def _key(a: str, b: str) -> tuple[str, str]:
        return (a, b) if a <= b else (b, a)

    def add(self, a: str, b: str) -> None:
        self.pairs.add(self._key(a, b))

    def conflicts(self, a: str, b: str) -> bool:
        return self._key(a, b) in self.pairs

    @classmethod
    def standard_crossroads(cls) -> "ConflictMatrix":
        """Conflict card for a conventional 4-arm junction with through
        movements NB/SB/EB/WB and right turns (left-hand traffic:
        right turns cross opposing through traffic)."""
        m = cls()
        th = {"NB_TH", "SB_TH", "EB_TH", "WB_TH"}
        rt = {"NB_RT", "SB_RT", "EB_RT", "WB_RT"}
        opposing = {"NB": "SB", "SB": "NB", "EB": "WB", "WB": "EB"}
        cross = {"NB": {"EB", "WB"}, "SB": {"EB", "WB"},
                 "EB": {"NB", "SB"}, "WB": {"NB", "SB"}}

        def dir_of(mid: str) -> str:
            return mid.split("_")[0]

        all_m = th | rt
        for a in all_m:
            for b in all_m:
                if a >= b:
                    continue
                da, db = dir_of(a), dir_of(b)
                a_rt, b_rt = a.endswith("RT"), b.endswith("RT")
                # cross-street movements always conflict
                if db in cross[da]:
                    m.add(a, b)
                # right turn conflicts with opposing through (LHT)
                elif opposing[da] == db and (a_rt != b_rt):
                    m.add(a, b)
                # opposing right turns can run together (diagonal);
                # opposing throughs can run together.
        return m


class DegradedMode(IntEnum):
    """Fail-degraded ladder. Every adapter must report which rung the
    field controller is on. Rungs only ever go DOWN automatically;
    going back up requires an explicit, audited command."""
    CENTRAL_PLAN = 0        # running the plan we pushed
    LOCAL_ACTUATED = 1      # comms lost -> controller's own vehicle actuation
    LOCAL_FIXED_TIME = 2    # detection lost -> stored fixed-time plan
    FLASHING_AMBER = 3      # safety kernel tripped -> flash, junction uncontrolled
    DARK = 4                # power/hardware failure
