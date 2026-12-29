"""The operator's corridor registry and its approval workflow.

    DRAFT --preview--> PREVIEWED --approve--> APPROVED --publish--> PUBLISHED
                                                                      |
                                                                  RETIRED

Rules that are code, not convention:
  * the approver cannot be the author (maker-checker);
  * a schedule that fails the safety gate cannot reach APPROVED;
  * editing the schedule or the path sends it back to DRAFT, so an
    approval always refers to exactly what was previewed;
  * every state change is written to the hash-chained audit log;
  * an on-demand hold (ambulance / VIP) needs a named requester and a
    reason, is capped by the envelope, expires on its own, and ends the
    moment someone cancels it.
"""
from __future__ import annotations

import json
import threading
import uuid
from dataclasses import dataclass, field
from datetime import time
from enum import Enum
from pathlib import Path
from typing import Callable, Optional

from ..audit.log import AuditLog
from ..engine import hold as hold_eng
from ..engine.preview import preview as run_preview
from ..models.corridor import Corridor
from ..models.hold import GreenHold
from ..models.plan import TimingPlan
from ..models.safety import SafetyEnvelope
from ..network.pathbuilder import RouteSignal


class Status(str, Enum):
    DRAFT = "draft"
    PREVIEWED = "previewed"
    APPROVED = "approved"
    PUBLISHED = "published"
    RETIRED = "retired"


class StoreError(ValueError):
    """A refused operation. The message is meant to be shown to an operator."""


@dataclass
class OnDemand:
    id: str
    corridor_id: str
    direction: int
    start_s: float           # seconds since midnight when it opens at signal 1
    length_s: float
    requested_by: str
    reason: str
    design_speed_kmph: float
    status: str = "active"   # active | ended | cancelled
    override_recovery: bool = False


@dataclass
class Record:
    id: str
    name: str
    author: str
    corridor: Corridor
    plans: dict[str, TimingPlan]
    signals: list[RouteSignal]
    start: tuple[float, float]
    end: tuple[float, float]
    status: Status = Status.DRAFT
    schedule: list[GreenHold] = field(default_factory=list)   # unapproved drafts
    result: dict = field(default_factory=dict)                 # preview, per direction
    approver: str = ""
    note: str = ""
    demo: bool = False


class CorridorStore:
    def __init__(self, audit: Optional[AuditLog] = None,
                 envelope: Optional[SafetyEnvelope] = None,
                 on_publish: Optional[Callable[[Record], None]] = None,
                 on_retire: Optional[Callable[[Record], None]] = None):
        self.audit = audit or AuditLog()
        self.envelope = envelope or SafetyEnvelope()
        self.records: dict[str, Record] = {}
        self.ondemand: dict[str, OnDemand] = {}
        self.on_publish, self.on_retire = on_publish, on_retire
        self._lock = threading.RLock()

    # -- read ------------------------------------------------------------ #
    def get(self, rid: str) -> Record:
        try:
            return self.records[rid]
        except KeyError:
            raise StoreError(f"no corridor {rid!r}")

    # -- create / edit ----------------------------------------------------#
    def add(self, rec: Record) -> Record:
        with self._lock:
            if rec.id in self.records:
                raise StoreError(f"corridor id {rec.id!r} already exists")
            self.records[rec.id] = rec
            self.audit.write("corridor.created", actor=rec.author,
                             corridor_id=rec.id, name=rec.name,
                             signals=len(rec.corridor.junctions),
                             length_m=round(rec.corridor.length_m))
        return rec

    def set_schedule(self, rid: str, actor: str, direction: int,
                     opens: list[time], length_s: float = 600.0,
                     design_speed_kmph: float = 35.0,
                     recovery_s: float = 300.0) -> GreenHold:
        """Replace the draft schedule for one direction. The safety gate
        runs here, so an unsafe schedule is refused while it is typed."""
        with self._lock:
            r = self.get(rid)
            if r.status in (Status.PUBLISHED, Status.RETIRED):
                raise StoreError("a published corridor is changed by "
                                 "retiring it and drafting a new schedule")
            if length_s > self.envelope.max_hold_s:
                raise StoreError(
                    f"{length_s:.0f} s is longer than the safety envelope "
                    f"allows ({self.envelope.max_hold_s:.0f} s) for one hold")
            try:
                h = GreenHold(corridor_id=rid, direction=direction,
                              design_speed_kmph=design_speed_kmph,
                              length_s=length_s, opens=opens,
                              recovery_s=recovery_s, approved_by="")
            except ValueError as e:
                errs = getattr(e, "errors", None)
                msg = (errs()[0]["msg"] if callable(errs) else str(e))
                raise StoreError(msg.replace("Value error, ", ""))
            r.schedule = [x for x in r.schedule if x.direction != direction] + [h]
            r.schedule.sort(key=lambda x: -x.direction)
            r.result.pop(str(direction), None)
            r.status, r.approver = Status.DRAFT, ""
            self.audit.write("corridor.schedule.set", actor=actor,
                             corridor_id=rid, direction=direction,
                             windows=len(opens), length_s=length_s)
            return h

    def clear_schedule(self, rid: str, actor: str, direction: int) -> None:
        with self._lock:
            r = self.get(rid)
            r.schedule = [x for x in r.schedule if x.direction != direction]
            r.result.pop(str(direction), None)
            r.status, r.approver = Status.DRAFT, ""
            self.audit.write("corridor.schedule.cleared", actor=actor,
                             corridor_id=rid, direction=direction)

    # -- preview -----------------------------------------------------------#
    def preview(self, rid: str, actor: str, main_vph: float = 1800.0,
                cross_vph: float = 450.0) -> dict:
        with self._lock:
            r = self.get(rid)
            if not r.schedule:
                raise StoreError("add a schedule first; there is nothing to "
                                 "preview")
            out = {}
            for h in r.schedule:
                out[str(h.direction)] = run_preview(
                    r.corridor, r.plans, h, main_vph=main_vph,
                    cross_vph=cross_vph)
            r.result = out
            if r.status in (Status.DRAFT, Status.PREVIEWED):
                r.status = Status.PREVIEWED
            self.audit.write("corridor.previewed", actor=actor, corridor_id=rid,
                             main_vph=main_vph, cross_vph=cross_vph,
                             net_veh_h_per_day={d: v["per_day"]["net_veh_h"]
                                                for d, v in out.items()})
            return out

    # -- approve / publish -------------------------------------------------#
    def approve(self, rid: str, approver: str) -> Record:
        with self._lock:
            r = self.get(rid)
            approver = approver.strip()
            if r.status != Status.PREVIEWED:
                raise StoreError("preview the schedule first: an approval has "
                                 "to be about numbers the approver has seen")
            if not approver:
                raise StoreError("the approver's name is required")
            if approver.casefold() == r.author.strip().casefold():
                raise StoreError("the approver cannot be the person who "
                                 "drafted the schedule (maker-checker)")
            if {str(h.direction) for h in r.schedule} - set(r.result):
                raise StoreError("preview is out of date for a direction")
            checked = []
            for h in r.schedule:
                a = h.model_copy(update={"approved_by": approver})
                a.check(self.envelope)          # the gate, again, at approval
                checked.append(a)
            r.schedule, r.approver, r.status = checked, approver, Status.APPROVED
            self.audit.write("corridor.approved", actor=approver,
                             corridor_id=rid, author=r.author)
            return r

    def publish(self, rid: str, actor: str) -> Record:
        with self._lock:
            r = self.get(rid)
            if r.status != Status.APPROVED:
                raise StoreError("only an approved corridor can be published")
            r.status = Status.PUBLISHED
            if self.on_publish:
                self.on_publish(r)
            self.audit.write("corridor.published", actor=actor, corridor_id=rid,
                             windows={str(h.direction): len(h.opens)
                                      for h in r.schedule})
            return r

    def retire(self, rid: str, actor: str, reason: str = "") -> Record:
        with self._lock:
            r = self.get(rid)
            r.status = Status.RETIRED
            for o in self.ondemand.values():
                if o.corridor_id == rid and o.status == "active":
                    o.status = "cancelled"
            if self.on_retire:
                self.on_retire(r)
            self.audit.write("corridor.retired", actor=actor, corridor_id=rid,
                             reason=reason)
            return r

    # -- on demand -----------------------------------------------------------#
    def start_now(self, rid: str, actor: str, reason: str, now_s: float,
                  direction: int = 1, length_s: float = 600.0,
                  design_speed_kmph: float = 35.0,
                  lead_s: float = 60.0) -> OnDemand:
        """Open a held green starting `lead_s` from now. The lead lets the
        cross streets clear before the first signal turns."""
        with self._lock:
            r = self.get(rid)
            if r.status in (Status.RETIRED,):
                raise StoreError("this corridor is retired")
            if not actor.strip():
                raise StoreError("who is requesting this? a name is required")
            if not reason.strip():
                raise StoreError("a reason is required (it goes in the audit "
                                 "log)")
            if length_s > self.envelope.max_hold_s:
                raise StoreError(f"{length_s:.0f} s is more than the envelope "
                                 f"allows ({self.envelope.max_hold_s:.0f} s)")
            if direction not in (-1, 1):
                raise StoreError("direction must be 1 or -1")
            self._expire(now_s)
            for o in self.ondemand.values():
                if o.corridor_id == rid and o.status == "active":
                    raise StoreError("a hold is already running on this "
                                     "corridor; cancel it or let it end")
            start = now_s + lead_s
            end = start + length_s
            clash = []
            for h in r.schedule:
                if h.direction != direction or not r.status == Status.PUBLISHED:
                    continue
                for o in h.opens_s:
                    if start < o + h.length_s + h.recovery_s and end + h.recovery_s > o:
                        clash.append(o)
            if clash:
                raise StoreError(
                    "this overlaps a scheduled window at "
                    f"{hold_eng_hhmm(clash[0])} or its recovery gap. Wait, or "
                    "shorten it, or cancel the scheduled window first")
            od = OnDemand(uuid.uuid4().hex[:8], rid, direction, start, length_s,
                          actor.strip(), reason.strip(), design_speed_kmph)
            self.ondemand[od.id] = od
            self.audit.write("hold.ondemand.started", actor=od.requested_by,
                             corridor_id=rid, hold_id=od.id, reason=od.reason,
                             start_s=round(start), length_s=length_s,
                             direction=direction)
            return od

    def cancel_ondemand(self, hold_id: str, actor: str) -> OnDemand:
        with self._lock:
            o = self.ondemand.get(hold_id)
            if o is None:
                raise StoreError("no such hold")
            if o.status == "active":
                o.status = "cancelled"
                self.audit.write("hold.ondemand.cancelled", actor=actor,
                                 corridor_id=o.corridor_id, hold_id=hold_id)
            return o

    def _expire(self, now_s: float) -> None:
        for o in self.ondemand.values():
            if o.status != "active":
                continue
            r = self.records.get(o.corridor_id)
            if r is None:
                continue
            last = r.corridor.junctions[-1].dist_from_start_m
            first = r.corridor.junctions[0].dist_from_start_m
            tail = abs(last - first) / (o.design_speed_kmph / 3.6)
            if now_s > o.start_s + o.length_s + tail:
                o.status = "ended"
                self.audit.write("hold.ondemand.ended",
                                 corridor_id=o.corridor_id, hold_id=o.id)

    def active_ondemand(self, now_s: float) -> list[OnDemand]:
        with self._lock:
            self._expire(now_s)
            return [o for o in self.ondemand.values() if o.status == "active"]


def hold_eng_hhmm(s: float) -> str:
    return f"{int(s // 3600):02d}:{int(s % 3600 // 60):02d}"
