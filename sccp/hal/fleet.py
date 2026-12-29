"""Fleet manager: the one place plans meet hardware.

Responsibilities:
  * Registration gate: refuse adapters that don't attest to a field
    safety kernel.
  * Rollout: validate -> audit(intent) -> push -> audit(outcome), per
    junction, with rejections surfaced, never swallowed.
  * Watchdog sweep: mark comms-lost controllers; the field device is
    trusted to have already dropped itself down the ladder.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from ..audit.log import AuditLog
from ..models.plan import PlanStatus, TimingPlan
from ..models.safety import DegradedMode
from .base import PlanRejected, SignalController


@dataclass
class RolloutResult:
    junction_id: str
    ok: bool
    checksum: Optional[str] = None
    error: str = ""


class Fleet:
    def __init__(self, audit: Optional[AuditLog] = None):
        self._controllers: dict[str, SignalController] = {}
        self.audit = audit or AuditLog()

    # ------------------------------------------------------------------ #
    def register(self, ctrl: SignalController) -> None:
        if not ctrl.supports_safety_kernel:
            raise ValueError(
                f"{ctrl.junction_id} ({ctrl.vendor}): no field safety "
                f"kernel attested -- registration refused. Retrofit the "
                f"controller or wrap it with a kernel-bearing interface "
                f"unit before it can join the fleet.")
        self._controllers[ctrl.junction_id] = ctrl
        self.audit.write("controller.registered",
                         junction_id=ctrl.junction_id, vendor=ctrl.vendor)

    def controller(self, junction_id: str) -> SignalController:
        return self._controllers[junction_id]

    @property
    def junction_ids(self) -> list[str]:
        return sorted(self._controllers)

    # ------------------------------------------------------------------ #
    def rollout(self, plans: list[TimingPlan],
                actor: str = "engine") -> list[RolloutResult]:
        results = []
        for plan in plans:
            jid = plan.junction_id
            self.audit.write("plan.push.intent", actor=actor,
                             junction_id=jid, checksum=plan.checksum(),
                             cycle_s=plan.cycle_s, offset_s=plan.offset_s)
            if jid not in self._controllers:
                results.append(RolloutResult(jid, False,
                                             error="unknown junction"))
                self.audit.write("plan.push.failed", junction_id=jid,
                                 error="unknown junction")
                continue
            try:
                cs = self._controllers[jid].push_plan(plan)
                plan.status = PlanStatus.ACTIVE
                results.append(RolloutResult(jid, True, checksum=cs))
                self.audit.write("plan.push.acked", junction_id=jid,
                                 checksum=cs)
            except (PlanRejected, ConnectionError) as e:
                results.append(RolloutResult(jid, False, error=str(e)))
                self.audit.write("plan.push.rejected", junction_id=jid,
                                 error=str(e))
        return results

    # ------------------------------------------------------------------ #
    def sweep(self) -> dict[str, DegradedMode]:
        """Poll status; report each junction's current rung."""
        modes: dict[str, DegradedMode] = {}
        for jid, ctrl in self._controllers.items():
            try:
                st = ctrl.get_status()
                if not ctrl.heartbeat_ok(st):
                    self.audit.write("controller.watchdog", junction_id=jid,
                                     detail="heartbeat stale")
                modes[jid] = st.mode
            except Exception as e:  # comms fully dead
                modes[jid] = DegradedMode.LOCAL_ACTUATED
                self.audit.write("controller.unreachable", junction_id=jid,
                                 error=str(e))
        return modes
