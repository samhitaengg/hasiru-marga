"""SUMO/TraCI adapter: the digital twin as a HAL device.

The twin speaks the same contract as real hardware, so every plan is
exercised end-to-end (validate -> push -> acknowledge -> observe) in
simulation before any field deployment. Import of `traci` is guarded:
the module is importable (and the rest of the repo testable) on
machines without SUMO installed.

Mapping notes:
  * A TimingPlan Stage maps to a SUMO phase pair: (green phase with
    duration green_s) + (yellow/all-red phase with duration
    amber_s + all_red_s).
  * SUMO's setProgramLogic replaces the junction's program; offsets are
    applied by shifting the phase start using setPhase/setPhaseDuration
    at activation time relative to the corridor reference clock.
  * State strings require the junction's controlled-link order, fetched
    from TraCI at connect time; movements are matched by the
    `movement_link_map` the caller supplies (movement_id -> link indices).
"""
from __future__ import annotations

import time as _time
from typing import Optional

from ..models.plan import TimingPlan
from ..models.safety import DegradedMode
from .base import ControllerStatus, PlanRejected, SignalController

try:  # SUMO optional at import time
    import traci  # type: ignore
    from traci import trafficlight as _tl  # noqa: F401
    _HAS_TRACI = True
except Exception:  # pragma: no cover
    traci = None
    _HAS_TRACI = False


class SumoController(SignalController):
    def __init__(self, junction_id: str, sumo_tls_id: str,
                 movement_link_map: dict[str, list[int]],
                 connection: Optional[object] = None):
        super().__init__(junction_id)
        if not _HAS_TRACI and connection is None:
            raise ImportError(
                "traci not available. Install SUMO and `pip install traci`, "
                "or inject a connection object for testing.")
        self.tls_id = sumo_tls_id
        self.link_map = movement_link_map
        self.conn = connection or traci
        self._active: Optional[TimingPlan] = None
        self._mode = DegradedMode.LOCAL_FIXED_TIME
        self._prog_id: Optional[str] = None
        self._holds: list[list] = []       # [open_s, close_s, stage, done]

    @property
    def vendor(self) -> str:
        return "sumo-traci"

    @property
    def supports_safety_kernel(self) -> bool:
        # SUMO enforces its own min durations & link conflicts via the
        # network's connection logic; adequate for a twin.
        return True

    # ------------------------------------------------------------------ #
    def _n_links(self) -> int:
        links = self.conn.trafficlight.getControlledLinks(self.tls_id)
        return len(links)

    def _state_string(self, green_movements: list[str], n: int,
                      amber: bool = False) -> str:
        chars = ["r"] * n
        for mid in green_movements:
            for idx in self.link_map.get(mid, []):
                if idx >= n:
                    raise PlanRejected(
                        f"movement {mid} maps to link {idx} but junction "
                        f"{self.tls_id} has only {n} links")
                chars[idx] = "y" if amber else "G"
        return "".join(chars)

    def push_plan(self, plan: TimingPlan) -> str:
        n = self._n_links()
        phases = []
        Phase = self.conn.trafficlight.Phase
        Logic = self.conn.trafficlight.Logic
        for st in plan.stages:
            phases.append(Phase(st.green_s,
                                self._state_string(st.movement_ids, n)))
            phases.append(Phase(st.amber_s,
                                self._state_string(st.movement_ids, n,
                                                   amber=True)))
            if st.all_red_s > 0:
                phases.append(Phase(st.all_red_s, "r" * n))
        self._prog_id = f"sccp-{plan.checksum()}"
        logic = Logic(programID=self._prog_id, type=0,
                      currentPhaseIndex=0, phases=phases)
        self.conn.trafficlight.setProgramLogic(self.tls_id, logic)

        # Apply offset relative to corridor clock: jump the program to the
        # point it would be at NOW if it had started `offset_s` after t0.
        sim_t = self.conn.simulation.getTime()
        into_cycle = (sim_t - plan.offset_s) % plan.cycle_s
        t = 0.0
        for i, ph in enumerate(phases):
            if t + ph.duration > into_cycle:
                self.conn.trafficlight.setPhase(self.tls_id, i)
                self.conn.trafficlight.setPhaseDuration(
                    self.tls_id, ph.duration - (into_cycle - t))
                break
            t += ph.duration

        self._active = plan
        self._mode = DegradedMode.CENTRAL_PLAN
        return plan.checksum()

    def get_status(self) -> ControllerStatus:
        return ControllerStatus(
            junction_id=self.junction_id,
            mode=self._mode,
            active_plan_checksum=self._active.checksum() if self._active else None,
            last_heartbeat_unix=_time.time(),
        )

    def command_degrade(self, target: DegradedMode, reason: str) -> None:
        self._mode = target
        if target >= DegradedMode.FLASHING_AMBER:
            n = self._n_links()
            self.conn.trafficlight.setRedYellowGreenState(self.tls_id, "y" * n)

    def request_restore(self, reason: str) -> bool:
        if self._active is not None:
            self.push_plan(self._active)
            return True
        return False


    # ------------------------------------------------------------------ #
    # Held green (green corridor, concept 1)                              #
    # ------------------------------------------------------------------ #
    def schedule_hold(self, open_s: float, close_s: float,
                      main_movements: list[str], cross_movements: list[str],
                      clearance_s: float = 6.0) -> None:
        """Hold `main_movements` green from open_s to close_s. Cross
        movements are stopped `clearance_s` earlier (3 s amber, then red),
        and the plan resumes at the cross stage after close_s. Call
        `tick(now)` every simulation step. A real adapter would send the
        controller a hold command and let ITS kernel do the transition."""
        self._holds.append({"open": open_s, "close": close_s,
                            "main": main_movements, "cross": cross_movements,
                            "clr": clearance_s, "step": 0})

    def tick(self, now: float) -> None:
        tl = self.conn.trafficlight
        for h in self._holds:
            n = self._n_links()
            main = [i for m in h["main"] for i in self.link_map.get(m, [])]
            cross = [i for m in h["cross"] for i in self.link_map.get(m, [])]
            st, t_open, t_close = h["step"], h["open"], h["close"]
            if st == 0 and now >= t_open - h["clr"]:
                cur = list(tl.getRedYellowGreenState(self.tls_id))
                for i in cross:
                    cur[i] = "y" if cur[i] in "Gg" else cur[i]
                tl.setRedYellowGreenState(self.tls_id, "".join(cur))
                h["step"] = 1
            elif st == 1 and now >= t_open - h["clr"] + 3:
                cur = list(tl.getRedYellowGreenState(self.tls_id))
                for i in cross:
                    cur[i] = "r"
                tl.setRedYellowGreenState(self.tls_id, "".join(cur))
                h["step"] = 2
            elif st == 2 and now >= t_open:
                cur = ["r"] * n
                for i in main:
                    cur[i] = "G"
                tl.setRedYellowGreenState(self.tls_id, "".join(cur))
                h["step"] = 3
            elif st == 3 and now >= t_close:
                cur = ["r"] * n
                for i in main:
                    cur[i] = "y"
                tl.setRedYellowGreenState(self.tls_id, "".join(cur))
                h["step"] = 4
            elif st == 4 and now >= t_close + 4:
                tl.setProgram(self.tls_id, self._prog_id)
                tl.setPhase(self.tls_id, 3)        # cross stage next
                h["step"] = 5
