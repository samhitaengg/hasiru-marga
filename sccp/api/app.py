"""Control-plane API.

Operator-facing surface: fleet status, plan rollout, degrade/restore,
audit tail, and a single-page status board at "/". Manual override
always wins: the degrade endpoint is deliberately friction-free, the
restore endpoint deliberately explicit.

Run:  uvicorn sccp.api.app:app --reload
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from ..advisor import TripAdvisor, hhmm, parse_hhmm, signal_state, stage_green

from ..audit.log import AuditLog
from ..hal.base import PlanRejected
from ..hal.fleet import Fleet
from ..models.plan import TimingPlan
from ..models.safety import DegradedMode

app = FastAPI(title="SCCP — Signal Control Plane", version="0.1.0")
app.add_middleware(GZipMiddleware, minimum_size=2000)

# Single-process wiring for v1; swap for DI + persistence later.
audit = AuditLog()
fleet = Fleet(audit=audit)

# Trip advisor (commuter app). None until configure_advisor() is called
# by the launcher (run_app.py); the ops endpoints work without it.
advisor: Optional[TripAdvisor] = None            # the default route
advisors: dict[str, TripAdvisor] = {}            # corridor id -> advisor
CLOCK_TZ = ZoneInfo("Asia/Kolkata")


def corridor_clock_s() -> float:
    """Corridor reference clock: seconds since local midnight. Field
    controllers must be disciplined to the same clock (GPS time)."""
    n = datetime.now(CLOCK_TZ)
    return n.hour * 3600 + n.minute * 60 + n.second + n.microsecond / 1e6


def fleet_mode(junction_id: str) -> DegradedMode:
    try:
        return fleet.controller(junction_id).get_status().mode
    except KeyError:
        return DegradedMode.CENTRAL_PLAN


def configure_advisor(a: TripAdvisor, *, default: bool = True) -> None:
    """Register an advisor under each corridor it serves. The first one
    registered (or any with default=True) answers requests that name no
    route."""
    global advisor
    a.mode_of = fleet_mode          # advice follows the live fleet state
    for cid in a.corridors:
        advisors[cid] = a
    if default or advisor is None:
        advisor = a


class DegradeRequest(BaseModel):
    target: DegradedMode
    reason: str
    actor: str


class RestoreRequest(BaseModel):
    reason: str
    actor: str


@app.get("/health")
def health():
    return {"ok": True, "junctions": len(fleet.junction_ids)}


@app.get("/fleet")
def fleet_status():
    out = []
    for jid in fleet.junction_ids:
        st = fleet.controller(jid).get_status()
        out.append({
            "junction_id": jid,
            "vendor": fleet.controller(jid).vendor,
            "mode": st.mode.name,
            "plan": st.active_plan_checksum,
            "faults": st.faults[-3:],
        })
    return out


@app.post("/plans/rollout")
def rollout(plans: list[TimingPlan], actor: str = "api"):
    """Plans arriving here have already passed pydantic validation --
    an invalid plan is rejected at parse time with a 422."""
    results = fleet.rollout(plans, actor=actor)
    return [r.__dict__ for r in results]


@app.post("/junctions/{junction_id}/degrade")
def degrade(junction_id: str, req: DegradeRequest):
    try:
        ctrl = fleet.controller(junction_id)
    except KeyError:
        raise HTTPException(404, "unknown junction")
    audit.write("operator.degrade", junction_id=junction_id,
                target=req.target.name, reason=req.reason, actor=req.actor)
    try:
        ctrl.command_degrade(req.target, req.reason)
    except PlanRejected as e:
        raise HTTPException(409, str(e))
    return {"ok": True}


@app.post("/junctions/{junction_id}/restore")
def restore(junction_id: str, req: RestoreRequest):
    try:
        ctrl = fleet.controller(junction_id)
    except KeyError:
        raise HTTPException(404, "unknown junction")
    ok = ctrl.request_restore(req.reason)
    audit.write("operator.restore", junction_id=junction_id,
                granted=ok, reason=req.reason, actor=req.actor)
    return {"granted": ok}


@app.get("/audit")
def audit_tail(n: int = 50):
    return {"chain_valid": audit.verify_chain(), "records": audit.tail(n)}


@app.get("/", response_class=HTMLResponse)
def board():
    rows = []
    for jid in fleet.junction_ids:
        st = fleet.controller(jid).get_status()
        rung = st.mode.value
        rows.append(
            f"<tr><td class='mono'>{jid}</td>"
            f"<td>{fleet.controller(jid).vendor}</td>"
            f"<td><span class='rung r{rung}'>{st.mode.name}</span></td>"
            f"<td class='mono'>{st.active_plan_checksum or '—'}</td></tr>")
    body = "".join(rows) or "<tr><td colspan=4>no controllers registered</td></tr>"
    return f"""<!doctype html><html><head><meta charset="utf-8">
<title>SCCP status board</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root {{ --bg:#16181d; --panel:#1e2128; --line:#2c313a; --ink:#e8e6e1;
  --dim:#8b929e; --amber:#f0a832; --ok:#4cc38a; --warn:#e5484d; }}
* {{ box-sizing:border-box; margin:0; }}
body {{ background:var(--bg); color:var(--ink);
  font:15px/1.5 "IBM Plex Sans","Segoe UI",system-ui,sans-serif; padding:2rem; }}
h1 {{ font-family:"Space Grotesk","IBM Plex Sans",sans-serif;
  font-size:1.15rem; letter-spacing:.14em; text-transform:uppercase;
  color:var(--amber); margin-bottom:.25rem; }}
p.sub {{ color:var(--dim); margin-bottom:1.5rem; font-size:.85rem; }}
table {{ width:100%; border-collapse:collapse; background:var(--panel);
  border:1px solid var(--line); }}
th,td {{ text-align:left; padding:.6rem .9rem; border-bottom:1px solid var(--line);
  font-size:.9rem; }}
th {{ color:var(--dim); font-weight:500; font-size:.72rem;
  letter-spacing:.1em; text-transform:uppercase; }}
.mono {{ font-family:"IBM Plex Mono",ui-monospace,monospace; font-size:.82rem; }}
.rung {{ padding:.15rem .55rem; border-radius:3px; font-size:.75rem;
  letter-spacing:.05em; }}
.r0 {{ background:rgba(76,195,138,.15); color:var(--ok); }}
.r1,.r2 {{ background:rgba(240,168,50,.15); color:var(--amber); }}
.r3,.r4 {{ background:rgba(229,72,77,.15); color:var(--warn); }}
</style></head><body>
<h1>Signal Control Plane</h1>
<p class="sub">fleet status · plans are pushed, lamps are never commanded ·
<a href="/audit" style="color:var(--amber)">audit trail</a> ·
<a href="/docs" style="color:var(--amber)">API</a></p>
<table><thead><tr><th>Junction</th><th>Adapter</th><th>Mode</th>
<th>Active plan</th></tr></thead><tbody>{body}</tbody></table>
</body></html>"""


# ---------------------------------------------------------------------- #
# Commuter app: best start time + speed advice                            #
# ---------------------------------------------------------------------- #
class PlanRequest(BaseModel):
    origin: tuple[float, float]            # lat, lon
    destination: tuple[float, float]
    earliest: str                          # "HH:MM"
    latest: str
    site: Optional[str] = None             # route id; default route if absent


class CommitRequest(BaseModel):
    corridor_id: str
    direction: int
    depart_s: float


def _advisor(site: Optional[str] = None) -> TripAdvisor:
    if site:
        if site not in advisors:
            raise HTTPException(404, f"unknown route {site!r}")
        return advisors[site]
    if advisor is None:
        raise HTTPException(503, "trip advisor not configured; start the "
                                 "server with run_app.py")
    return advisor


def _default_trip(c, adv: Optional[TripAdvisor] = None) -> dict:
    """A start a little before the first signal and a destination a
    little past the last one, on the line of the corridor. Where the
    road data can say, the longest stretch whose drivable route is not
    a detour (one-way carriageways make some points unreachable)."""
    import math

    def beyond(a, b, m):
        kx = 111_320.0 * math.cos(math.radians(a.lat))
        dx, dy = (a.lon - b.lon) * kx, (a.lat - b.lat) * 111_320.0
        n = math.hypot(dx, dy) or 1.0
        return (a.lat + dy / n * m / 111_320.0, a.lon + dx / n * m / kx)

    js = c.junctions

    def pick(end, nxt, into: bool):
        e = (end.lat, end.lon)
        for m in (240.0, 180.0, 120.0, 60.0):
            pt = beyond(end, nxt, m)
            if adv is None:
                return list(pt)
            leg = adv._leg_m(pt, e) if into else adv._leg_m(e, pt)
            if leg <= 1.4 * m + 30.0:
                return list(pt)
        return list(e)
    return {"origin": pick(js[0], js[1], True),
            "destination": pick(js[-1], js[-2], False)}


@app.get("/sites")
def sites():
    """The routes this deployment serves."""
    out = []
    for cid, a in advisors.items():
        c = a.corridors[cid]
        out.append({"id": cid, "name": c.name, "length_m": c.length_m,
                    "signals": len(c.junctions),
                    "has_hold": any(k[0] == cid for k in a.holds)})
    default = next(iter(advisor.corridors)) if advisor else None
    return {"sites": out, "default": default}


@app.get("/holds")
def holds(site: Optional[str] = None):
    """Green-corridor hold schedules and what they cost the cross streets."""
    from ..engine import hold as hold_eng
    a = _advisor(site)
    out = []
    for (cid, direction), h in a.holds.items():
        c = a.corridors[cid]
        out.append({"corridor_id": cid, "direction": direction,
                    "design_speed_kmph": h.design_speed_kmph,
                    "length_s": h.length_s, "approved_by": h.approved_by,
                    "opens": [hhmm(o) for o in h.opens_s],
                    "windows": {jid: [[hhmm(o, seconds=True),
                                       hhmm(e, seconds=True)] for o, e in w]
                                for jid, w in a._hold_win[(cid, direction)].items()},
                    "cost": hold_eng.cost(c, a.plans, h)})
    return {"holds": out}


@app.get("/advisor/context")
def advisor_context(site: Optional[str] = None):
    a = _advisor(site)
    out = []
    for c in ([a.corridors[site]] if site else a.corridors.values()):
        js = []
        for j in c.junctions:
            p = a.plans[j.junction_id]
            g0, g1 = stage_green(p, j.coordinated_stage_id)
            amber = next(s.amber_s for s in p.stages
                         if s.id == j.coordinated_stage_id)
            js.append({"id": j.junction_id, "name": j.name, "lat": j.lat,
                       "lon": j.lon, "dist_m": j.dist_from_start_m,
                       # published timing, so a client can draw lamps
                       "cycle_s": p.cycle_s, "offset_s": p.offset_s,
                       "g0": g0, "g1": g1, "amber_s": amber,
                       # held-green windows by direction ("1" / "-1")
                       "holds": {str(d): [[o, e] for o, e in
                                          a._hold_win[(c.id, d)][j.junction_id]]
                                 for (cid, d) in a.holds if cid == c.id}})
        path, path_cum = [], []
        for p_, d_ in zip(c.path, c.path_cum_m):
            if not path or d_ - path_cum[-1] >= 10.0:
                path.append([p_[0], p_[1]])
                path_cum.append(d_)
        out.append({"id": c.id, "name": c.name, "length_m": c.length_m,
                    "path": path, "path_cum": path_cum,
                    "junctions": js, "default_trip": _default_trip(c, a),
                    "hold_directions": sorted(d for (cid, d) in a.holds
                                              if cid == c.id)})
    now = corridor_clock_s()
    return {"corridors": out, "speed_limit_kmph": a.speed_limit_kmph,
            "now_s": now, "clock": hhmm(now, seconds=True),
            "bbox": a.roads.bbox if a.roads else None}


@app.get("/advisor/map")
def advisor_map(site: Optional[str] = None):
    a = _advisor(site)
    if a.roads is None:
        return {"roads": []}
    rank = {"primary": 2, "trunk": 2, "secondary": 2, "tertiary": 1}
    seen, roads = set(), []
    for e in a.roads.edges:
        key = tuple(sorted((e["u"], e["v"])))
        if key in seen:
            continue
        seen.add(key)
        pts = e.get("pts") or [list(a.roads.nodes[e["u"]]),
                               list(a.roads.nodes[e["v"]])]
        roads.append({"c": rank.get(e["hw"], 0),
                      "p": [[round(x, 5), round(y, 5)] for x, y in pts]})
    return {"roads": roads}


@app.get("/advisor/places")
def advisor_places(site: Optional[str] = None):
    """Names a traveler can type: the corridor's signals, then every
    named road in the covered area."""
    a = _advisor(site)
    out = [{"name": f"{j.name} signal", "lat": j.lat, "lon": j.lon,
            "kind": "signal"}
           for c in a.corridors.values() for j in c.junctions]
    if a.roads is not None:
        out += a.roads.named_places()
    return {"places": out}


@app.get("/advisor/locate")
def advisor_locate(lat: float, lon: float, site: Optional[str] = None):
    return _advisor(site).describe(lat, lon)


@app.post("/trips/plan")
def trips_plan(req: PlanRequest):
    a = _advisor(req.site)
    return a.plan(req.origin, req.destination, parse_hhmm(req.earliest),
                  parse_hhmm(req.latest))


@app.post("/trips/commit")
def trips_commit(req: CommitRequest):
    """The traveler took this slot: count them, so the next person's
    plan sees the corridor a little fuller."""
    a = _advisor(req.corridor_id)
    a.ledger.add(req.corridor_id, req.direction, req.depart_s)
    audit.write("trip.committed", corridor_id=req.corridor_id,
                direction=req.direction, slot=hhmm(req.depart_s))
    return {"ok": True}


@app.get("/trips/advice")
def trips_advice(corridor_id: str, direction: int,
                 dist_m: Optional[float] = None,
                 lat: Optional[float] = None, lon: Optional[float] = None,
                 t: Optional[float] = None):
    """Speed advice for the signals ahead. Position is either distance
    along the corridor or a GPS fix; `t` overrides the clock (simulated
    drives)."""
    a = _advisor(corridor_id)
    if corridor_id not in a.corridors:
        raise HTTPException(404, "unknown corridor")
    c = a.corridors[corridor_id]
    off = 0.0
    if dist_m is None:
        if lat is None or lon is None:
            raise HTTPException(422, "give dist_m or lat+lon")
        dist_m, off, _ = a.locate(c, lat, lon)
    now = corridor_clock_s() if t is None else t
    rows = a.advise(corridor_id, 1 if direction >= 0 else -1, dist_m, now)
    modes = {j.junction_id: fleet_mode(j.junction_id).name
             for j in c.junctions}
    return {"now_s": now, "clock": hhmm(now, seconds=True),
            "position_m": round(dist_m, 1), "off_corridor_m": round(off, 0),
            "rows": rows, "modes": modes}


@app.get("/app", response_class=HTMLResponse)
def commuter_app():
    return (Path(__file__).with_name("commuter.html")).read_text(
        encoding="utf-8")


# ---------------------------------------------------------------------- #
# Operator console                                                        #
# ---------------------------------------------------------------------- #
from ..hal.mock import MockController            # noqa: E402
from ..ops.build import advisor_for              # noqa: E402
from ..ops.store import CorridorStore            # noqa: E402
from .ops_api import make_router                 # noqa: E402

from ..city import get_city                     # noqa: E402
store = CorridorStore(audit=audit, envelope=get_city().envelope())


def _register(rec) -> None:
    """Publishing makes a corridor real for the rest of the system: its
    signals join the fleet, its plans roll out, and the commuter app can
    plan trips on it."""
    for j in rec.corridor.junctions:
        try:
            fleet.controller(j.junction_id)
        except KeyError:
            fleet.register(MockController(j.junction_id))
    fleet.rollout(list(rec.plans.values()), actor=f"console:{rec.approver}")
    configure_advisor(advisor_for(rec), default=advisor is None)


def _unregister(rec) -> None:
    advisors.pop(rec.id, None)


app.include_router(make_router(store, corridor_clock_s, _register, _unregister))
from .setup_api import make_router as _setup_router   # noqa: E402
app.include_router(_setup_router(audit))
