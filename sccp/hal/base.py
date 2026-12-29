"""Hardware Abstraction Layer: the adapter contract.

Architecture rule (non-negotiable):
    The control plane emits validated TimingPlans. Adapters translate
    them to vendor protocols. The FIELD controller keeps its own safety
    kernel -- conflict monitoring, min-green/amber/all-red enforcement,
    and watchdog fallback down the DegradedMode ladder. An adapter for
    hardware that lacks such a kernel MUST refuse to activate
    (`supports_safety_kernel` -> False fails fleet registration).

Adding a vendor == subclassing SignalController. Nothing above the
HAL changes. That is the entire plug-and-play claim, made concrete.
"""
from __future__ import annotations

import abc
import time as _time
from dataclasses import dataclass, field
from typing import Optional

from ..models.plan import TimingPlan
from ..models.safety import DegradedMode


@dataclass
class ControllerStatus:
    junction_id: str
    mode: DegradedMode
    active_plan_checksum: Optional[str]
    last_heartbeat_unix: float
    detail: str = ""
    faults: list[str] = field(default_factory=list)


class AdapterError(RuntimeError):
    pass


class PlanRejected(AdapterError):
    """Raised when the field controller (or its adapter) refuses a plan.
    A rejection is a normal, audited event -- never silently retried."""


class SignalController(abc.ABC):
    """One instance per physical (or simulated) junction controller."""

    #: seconds without a heartbeat before the fleet declares comms lost.
    WATCHDOG_S: float = 30.0

    def __init__(self, junction_id: str):
        self.junction_id = junction_id

    # ------------------------------------------------------------------ #
    # Capability declaration                                              #
    # ------------------------------------------------------------------ #
    @property
    @abc.abstractmethod
    def vendor(self) -> str: ...

    @property
    @abc.abstractmethod
    def supports_safety_kernel(self) -> bool:
        """Must be True for fleet registration. The kernel lives in the
        field device; this flag is the adapter attesting to it."""

    # ------------------------------------------------------------------ #
    # Commands (plans, never lamp states)                                 #
    # ------------------------------------------------------------------ #
    @abc.abstractmethod
    def push_plan(self, plan: TimingPlan) -> str:
        """Deliver a validated plan. Returns the plan checksum the
        controller acknowledged. Raises PlanRejected on refusal."""

    @abc.abstractmethod
    def get_status(self) -> ControllerStatus: ...

    @abc.abstractmethod
    def command_degrade(self, target: DegradedMode, reason: str) -> None:
        """Deliberately step DOWN the ladder (e.g. before maintenance)."""

    @abc.abstractmethod
    def request_restore(self, reason: str) -> bool:
        """Ask to climb back UP one rung. May be refused by the field
        kernel. Explicit + audited; never automatic."""

    # ------------------------------------------------------------------ #
    # Shared helpers                                                      #
    # ------------------------------------------------------------------ #
    def heartbeat_ok(self, status: ControllerStatus) -> bool:
        return (_time.time() - status.last_heartbeat_unix) < self.WATCHDOG_S
