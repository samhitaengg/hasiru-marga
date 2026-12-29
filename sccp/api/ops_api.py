"""Operator console API: define, schedule, preview, approve, publish."""
from __future__ import annotations

from datetime import time
from pathlib import Path
from typing import Callable, Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field

from ..advisor import hhmm, parse_hhmm, stage_green
from ..engine import hold as hold_eng
from ..network.pathbuilder import MajorGraph, SignalIndex, corridor_from_route, signals_along
from ..city import get_city
from ..ops.build import advisor_for, build_record
from ..ops.store import CorridorStore, Record, StoreError


class Pt(BaseModel):
    lat: float
    lon: float


class RouteReq(BaseModel):
    start: Pt
    end: Pt


class CreateReq(RouteReq):
    id: str = ""
    name: str
    author: str


class ScheduleReq(BaseModel):
    actor: str
    direction: int = 1
    opens: list[str]
    length_s: float = 600.0
    design_speed_kmph: Optional[float] = None   # city pack hold_speed_kmph
    recovery_s: Optional[float] = None          # city pack recovery_s


class PreviewReq(BaseModel):
    actor: str
    main_vph: float = Field(1800.0, gt=0, le=6000)
    cross_vph: float = Field(450.0, ge=0, le=3000)


class ActorReq(BaseModel):
    actor: str
    reason: str = ""


class StartNowReq(BaseModel):
    actor: str
    reason: str
    direction: int = 1
    length_s: float = 600.0
    design_speed_kmph: Optional[float] = None


def make_router(store: CorridorStore, clock: Callable[[], float],
                register: Callable[[Record], None],
                unregister: Callable[[Record], None]) -> APIRouter:
    r = APIRouter()
    store.on_publish, store.on_retire = register, unregister

    def guard(fn, *a, **k):
        try:
            return fn(*a, **k)
        except StoreError as e:
            raise HTTPException(409, str(e))
        except ValueError as e:
            raise HTTPException(422, str(e))

    def thin(pts, every_m=25.0):
        out, last = [pts[0]], 0
        for i, p in enumerate(pts):
            if i and i % max(1, int(every_m // 4)) == 0:
                out.append(p)
        if out[-1] != pts[-1]:
            out.append(pts[-1])
        return [[round(a, 5), round(b, 5)] for a, b in out]

    def summary(rec: Record) -> dict:
        c = rec.corridor
        net = {d: v["per_day"]["net_veh_h"] for d, v in rec.result.items()}
        return {"id": rec.id, "name": rec.name, "status": rec.status.value,
                "author": rec.author, "approver": rec.approver,
                "length_m": round(c.length_m), "signals": len(c.junctions),
                "demo": rec.demo,
                "windows": {str(h.direction): len(h.opens) for h in rec.schedule},
                "net_veh_h_per_day": net,
                "start": {"lat": rec.start[0], "lon": rec.start[1]},
                "end": {"lat": rec.end[0], "lon": rec.end[1]}}

    @r.get("/ops/config")
    def city_config():
        """What the browser pages need to know about the active city."""
        return get_city().public()

    @r.get("/console", response_class=HTMLResponse)
    def console():
        return (Path(__file__).with_name("console.html")).read_text(
            encoding="utf-8")

    def _replays() -> Path:
        return get_city().replays_dir

    @r.get("/compare", response_class=HTMLResponse)
    def compare_page():
        return (Path(__file__).with_name("compare.html")).read_text(
            encoding="utf-8")

    @r.get("/compare/replays")
    def replays():
        return {"replays": sorted(p.name[len("replay_"):-len(".json.gz")]
                                  for p in _replays().glob("replay_*.json.gz"))}

    @r.get("/compare/replay/{cid}")
    def replay(cid: str):
        f = _replays() / f"replay_{cid}.json.gz"
        if not f.is_file() or "/" in cid or ".." in cid:
            raise HTTPException(404, "no recorded replay for that corridor. "
                                f"Record one: python sim/run_hold_experiment.py {cid} --record")
        return FileResponse(f, media_type="application/json",
                            headers={"Content-Encoding": "gzip"})

    @r.get("/ops/basemap")
    def basemap(level: int = 1):
        g = MajorGraph.load()
        if level <= 1:
            es = [e for e in g.map_edges(max_class=1)]
        else:
            es = [e for e in g.map_edges(max_class=2) if e["c"] == 2]
        return {"roads": [{"c": e["c"], "p": [[round(a, 5), round(b, 5)]
                                              for a, b in e["p"]]} for e in es]}

    @r.post("/ops/route")
    def route(req: RouteReq):
        g, idx = MajorGraph.load(), SignalIndex.load()
        rt = g.route((req.start.lat, req.start.lon), (req.end.lat, req.end.lon))
        if rt is None:
            raise HTTPException(409, "no drivable route between those points "
                                     "on the major-road map")
        sg = signals_along(rt, idx)
        gaps = [s.gap_m for s in sg[1:]]
        return {"length_m": round(rt.length_m), "path": thin(rt.pts),
                "signals": [s.as_dict() for s in sg],
                "summary": {"signals": len(sg),
                            "pedestrian": sum(s.crossing for s in sg),
                            "turns": sum(s.turn in ("left", "right") for s in sg),
                            "max_gap_m": round(max(gaps)) if gaps else 0,
                            "median_gap_m": round(sorted(gaps)[len(gaps) // 2])
                            if gaps else 0}}

    @r.get("/ops/corridors")
    def list_corridors():
        return {"corridors": [summary(x) for x in store.records.values()],
                "clock": hhmm(clock(), seconds=True), "now_s": clock(),
                "max_hold_s": store.envelope.max_hold_s}

    @r.post("/ops/corridors")
    def create(req: CreateReq):
        rid = req.id.strip() or "C" + str(len(store.records) + 1).zfill(2)
        if not req.author.strip():
            raise HTTPException(422, "your name is required")
        rec = guard(build_record, rid, req.name.strip() or rid,
                    (req.start.lat, req.start.lon), (req.end.lat, req.end.lon),
                    req.author.strip())
        guard(store.add, rec)
        return summary(rec)

    @r.get("/ops/corridors/{rid}")
    def detail(rid: str):
        rec = guard(store.get, rid)
        c = rec.corridor
        sig = {s.id: s for s in rec.signals}
        js = []
        for j in c.junctions:
            p = rec.plans[j.junction_id]
            g0, g1 = stage_green(p, j.coordinated_stage_id)
            s = sig[j.junction_id]
            wins = {str(h.direction): [[o, e] for o, e in
                                       hold_eng.windows_at(c, h, j.dist_from_start_m)]
                    for h in rec.schedule}
            js.append({**s.as_dict(), "name": j.name, "dist_m": j.dist_from_start_m,
                       "cycle_s": p.cycle_s, "offset_s": p.offset_s,
                       "g0": g0, "g1": g1, "windows": wins})
        now = clock()
        return {**summary(rec), "path": thin([tuple(p) for p in c.path]),
                "junctions": js, "result": rec.result,
                "schedule": [{"direction": h.direction, "opens": [hhmm(o) for o in h.opens_s],
                              "length_s": h.length_s,
                              "design_speed_kmph": h.design_speed_kmph,
                              "recovery_s": h.recovery_s,
                              "approved_by": h.approved_by} for h in rec.schedule],
                "ondemand": [o.__dict__ for o in store.ondemand.values()
                             if o.corridor_id == rid],
                "now_s": now, "max_hold_s": store.envelope.max_hold_s,
                "has_replay": (_replays() / f"replay_{rid}.json.gz").is_file()}

    @r.put("/ops/corridors/{rid}/schedule")
    def schedule(rid: str, req: ScheduleReq):
        try:
            opens = [parse_hhmm(o) for o in req.opens]
        except Exception:
            raise HTTPException(422, "times must look like 07:30")
        opens = sorted({time(int(o // 3600), int(o % 3600 // 60)) if not isinstance(o, time) else o
                        for o in opens})
        guard(store.set_schedule, rid, req.actor.strip() or "operator",
              req.direction, opens, req.length_s, req.design_speed_kmph or get_city().traffic.hold_speed_kmph,
              req.recovery_s if req.recovery_s is not None else get_city().recovery_s)
        return summary(store.get(rid))

    @r.delete("/ops/corridors/{rid}/schedule/{direction}")
    def clear(rid: str, direction: int, actor: str = "operator"):
        guard(store.clear_schedule, rid, actor, direction)
        return summary(store.get(rid))

    @r.post("/ops/corridors/{rid}/preview")
    def preview(rid: str, req: PreviewReq):
        guard(store.preview, rid, req.actor.strip() or "operator",
              req.main_vph, req.cross_vph)
        return summary(store.get(rid))

    @r.post("/ops/corridors/{rid}/approve")
    def approve(rid: str, req: ActorReq):
        guard(store.approve, rid, req.actor)
        return summary(store.get(rid))

    @r.post("/ops/corridors/{rid}/publish")
    def publish(rid: str, req: ActorReq):
        guard(store.publish, rid, req.actor.strip() or "operator")
        return summary(store.get(rid))

    @r.post("/ops/corridors/{rid}/retire")
    def retire(rid: str, req: ActorReq):
        guard(store.retire, rid, req.actor.strip() or "operator", req.reason)
        return summary(store.get(rid))

    @r.post("/ops/corridors/{rid}/start-now")
    def start_now(rid: str, req: StartNowReq):
        od = guard(store.start_now, rid, req.actor, req.reason, clock(),
                   req.direction, req.length_s,
                   req.design_speed_kmph or get_city().traffic.hold_speed_kmph)
        return od.__dict__

    @r.post("/ops/holds/{hold_id}/cancel")
    def cancel(hold_id: str, req: ActorReq):
        return guard(store.cancel_ondemand, hold_id,
                     req.actor.strip() or "operator").__dict__

    return r
