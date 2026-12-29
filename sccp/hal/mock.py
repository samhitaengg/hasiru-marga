"""Mock controller: a software stand-in for a real field device.

It deliberately implements the *field-side* checks too (re-validating
the plan against its own stored safety envelope), because that is what
a real controller with a safety kernel does -- and testing the
rejection path is more valuable than testing the happy path.
"""
from __future__ import annotations

import time as _time
from typing import Optional

from ..models.plan import TimingPlan
from ..models.safety import DegradedMode, SafetyEnvelope
from .base import ControllerStatus, PlanRejected, SignalController


class MockController(SignalController):
    def __init__(self, junction_id: str,
                 field_envelope: Optional[SafetyEnvelope] = None,
                 comms_up: bool = True):
        super().__init__(junction_id)
        self.field_envelope = field_envelope or SafetyEnvelope()
        self.comms_up = comms_up
        self._mode = DegradedMode.LOCAL_FIXED_TIME  # boots on stored plan
        self._active: Optional[TimingPlan] = None
        self._faults: list[str] = []
        self._last_beat = _time.time()

    @property
    def vendor(self) -> str:
        return "sccp-mock"

    @property
    def supports_safety_kernel(self) -> bool:
        return True

    # ------------------------------------------------------------------ #
    def push_plan(self, plan: TimingPlan) -> str:
        if not self.comms_up:
            raise ConnectionError(f"{self.junction_id}: comms down")
        # Field-side re-validation (defence in depth): the device checks
        # the plan against ITS envelope, which may be stricter than ours.
        for st in plan.stages:
            if st.green_s < self.field_envelope.min_green_s:
                raise PlanRejected(
                    f"field kernel: stage {st.id} green {st.green_s}s below "
                    f"device minimum {self.field_envelope.min_green_s}s")
        if plan.cycle_s > self.field_envelope.max_cycle_s:
            raise PlanRejected(
                f"field kernel: cycle {plan.cycle_s}s exceeds device "
                f"maximum {self.field_envelope.max_cycle_s}s")
        self._active = plan
        self._mode = DegradedMode.CENTRAL_PLAN
        self._last_beat = _time.time()
        return plan.checksum()

    def get_status(self) -> ControllerStatus:
        if self.comms_up:
            self._last_beat = _time.time()
        return ControllerStatus(
            junction_id=self.junction_id,
            mode=self._mode,
            active_plan_checksum=self._active.checksum() if self._active else None,
            last_heartbeat_unix=self._last_beat,
            faults=list(self._faults),
        )

    def command_degrade(self, target: DegradedMode, reason: str) -> None:
        if target < self._mode:
            raise PlanRejected("command_degrade cannot move UP the ladder; "
                               "use request_restore")
        self._mode = target
        self._faults.append(f"degraded to {target.name}: {reason}")

    def request_restore(self, reason: str) -> bool:
        if self._mode == DegradedMode.DARK:
            return False  # needs a site visit, not a packet
        if self._mode > DegradedMode.CENTRAL_PLAN:
            self._mode = DegradedMode(self._mode - 1)
            self._faults.append(f"restored one rung to {self._mode.name}: {reason}")
            return True
        return True

    # test helpers ------------------------------------------------------ #
    def simulate_comms_loss(self) -> None:
        self.comms_up = False
        self._mode = DegradedMode.LOCAL_ACTUATED  # field watchdog behaviour
