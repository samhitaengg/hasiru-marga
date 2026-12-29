"""Interactive digital twin: watch in sumo-gui, control from a browser.

This is the control-room demo in miniature: SUMO renders the network
live (vehicles, queues, signal heads), while a small web panel at
http://localhost:8100 lets you -- mid-simulation --

  * switch the whole corridor between UNCOORDINATED and GREEN WAVE
  * change the wave's design speed and re-coordinate on the fly
  * degrade any junction to FLASHING AMBER (watch its queues grow)
    and restore it -- through the same audited HAL path as everything
    else. Manual override always wins.

Feeding traffic data: pass demand on the command line (or edit
sim/build_demand.py for finer control):

    python sim/run_interactive.py --gui --main-nb 900 --cross 200

Run headless (no GUI, panel only) with --headless; useful on servers.
TraCI is single-threaded, so the web server only ENQUEUES commands;
the simulation loop is the sole consumer.
"""
from __future__ import annotations

import argparse
import json
import queue
import sys
import time
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from sccp.city import get_city  # noqa: E402

import traci  # noqa: E402

from sccp.audit.log import AuditLog                    # noqa: E402
from sccp.engine import coordinate                      # noqa: E402
from sccp.hal.fleet import Fleet                        # noqa: E402
from sccp.hal.sumo import SumoController                # noqa: E402
from sccp.models import DegradedMode                    # noqa: E402
from sccp.network.loader import (corridor_from_points,  # noqa: E402
                                 load_signals_geojson)
from sim.build_demand import build as build_demand      # noqa: E402
from sim.build_network import build as build_network    # noqa: E402
from sim.run_experiment import (WAYPOINTS, make_plans,  # noqa: E402
                                movement_link_map)

OUT = ROOT / "sim" / "out"
CMDS: "queue.Queue[dict]" = queue.Queue()
STATE: dict = {"lock": threading.Lock(), "data": {}}


# ---------------------------------------------------------------------- #
# Web control panel (enqueue-only; never touches TraCI directly)          #
# ---------------------------------------------------------------------- #
PANEL = """<!doctype html><html><head><meta charset="utf-8">
<title>SCCP live control</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{--bg:#16181d;--panel:#1e2128;--line:#2c313a;--ink:#e8e6e1;
--dim:#8b929e;--amber:#f0a832;--ok:#4cc38a;--warn:#e5484d;}
*{box-sizing:border-box;margin:0}
body{background:var(--bg);color:var(--ink);padding:1.5rem;
font:15px/1.5 "IBM Plex Sans","Segoe UI",system-ui,sans-serif}
h1{font-family:"Space Grotesk",sans-serif;font-size:1.05rem;
letter-spacing:.14em;text-transform:uppercase;color:var(--amber)}
p.sub{color:var(--dim);font-size:.82rem;margin:.2rem 0 1.2rem}
.row{display:flex;gap:.6rem;flex-wrap:wrap;margin-bottom:1rem;align-items:center}
button{background:var(--panel);border:1px solid var(--line);color:var(--ink);
padding:.5rem .9rem;border-radius:4px;cursor:pointer;font:inherit;font-size:.85rem}
button:hover{border-color:var(--amber)}
button.active{border-color:var(--amber);color:var(--amber)}
input{background:var(--panel);border:1px solid var(--line);color:var(--ink);
padding:.45rem;width:5rem;border-radius:4px;font:inherit}
table{width:100%;border-collapse:collapse;background:var(--panel);
border:1px solid var(--line)}
th,td{text-align:left;padding:.5rem .8rem;border-bottom:1px solid var(--line);
font-size:.85rem}
th{color:var(--dim);font-size:.7rem;letter-spacing:.1em;text-transform:uppercase}
.mono{font-family:"IBM Plex Mono",monospace;font-size:.8rem}
.m0{color:var(--ok)}.m1,.m2{color:var(--amber)}.m3,.m4{color:var(--warn)}
.bar{display:inline-block;height:.6rem;background:var(--amber);vertical-align:middle}
#clock{color:var(--dim);font-size:.82rem;margin-left:auto}
</style></head><body>
<h1>Signal Control Plane — live</h1>
<p class="sub">plans are pushed, lamps are never commanded · watch the
network in sumo-gui</p>
<div class="row">
 <button id="b-unc" onclick="cmd({action:'uncoordinated'})">Uncoordinated</button>
 <button id="b-gw" onclick="cmd({action:'greenwave'})">Green wave</button>
 <label>design speed <input id="spd" type="number" value="40" min="10" max="70"> km/h</label>
 <button onclick="cmd({action:'greenwave',speed:+document.getElementById('spd').value})">Re-coordinate</button>
 <span id="clock"></span>
</div>
<table><thead><tr><th>junction</th><th>mode</th><th>queue (veh)</th>
<th></th><th>actions</th></tr></thead><tbody id="tb"></tbody></table>
<script>
async function cmd(c){await fetch('/cmd',{method:'POST',body:JSON.stringify(c)});}
async function tick(){
 const s=await (await fetch('/state')).json();
 document.getElementById('clock').textContent=
   `t=${s.sim_time}s · scenario: ${s.scenario} · running: ${s.vehicles} veh`;
 document.getElementById('b-unc').className=s.scenario=='uncoordinated'?'active':'';
 document.getElementById('b-gw').className=s.scenario.startsWith('greenwave')?'active':'';
 document.getElementById('tb').innerHTML=(s.junctions||[]).map(j=>
  `<tr><td class="mono">${j.id}</td>
   <td class="m${j.rung}">${j.mode}</td>
   <td>${j.queue}</td>
   <td><span class="bar" style="width:${Math.min(j.queue*4,160)}px"></span></td>
   <td><button onclick="cmd({action:'degrade',junction:'${j.id}'})">flash amber</button>
       <button onclick="cmd({action:'restore',junction:'${j.id}'})">restore</button></td>
  </tr>`).join('');
}
setInterval(tick,1000);tick();
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):  # silence
        pass

    def _send(self, body: bytes, ctype: str = "application/json"):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/state":
            with STATE["lock"]:
                self._send(json.dumps(STATE["data"]).encode())
        else:
            self._send(PANEL.encode(), "text/html")

    def do_POST(self):
        if self.path == "/cmd":
            n = int(self.headers.get("Content-Length", 0))
            CMDS.put(json.loads(self.rfile.read(n) or b"{}"))
            self._send(b'{"ok":true}')


# ---------------------------------------------------------------------- #
def apply_scenario(fleet: Fleet, corridor, base_plans, name: str,
                   speed: float) -> str:
    plans = {k: p.model_copy(deep=True) for k, p in base_plans.items()}
    if name == "greenwave":
        coordinate(corridor, plans, speed)
        label = f"greenwave@{speed:.0f}km/h"
    else:
        for p in plans.values():
            p.offset_s = 0.0
        label = "uncoordinated"
    fleet.rollout(list(plans.values()), actor="panel")
    return label


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--gui", action="store_true", default=True)
    ap.add_argument("--headless", dest="gui", action="store_false")
    ap.add_argument("--port", type=int, default=8100,
                    help="control panel port (NOT 8000 -- Django lives there)")
    ap.add_argument("--main-nb", type=float, default=700)
    ap.add_argument("--main-sb", type=float, default=300)
    ap.add_argument("--cross", type=float, default=120)
    ap.add_argument("--design-speed", type=float, default=40.0)
    ap.add_argument("--end", type=int, default=36000)
    ap.add_argument("--step-delay", type=float, default=0.0,
                    help="seconds of wall time per sim step (headless pacing; "
                         "in GUI mode use the delay slider instead)")
    args = ap.parse_args()

    OUT.mkdir(parents=True, exist_ok=True)
    inv = load_signals_geojson(get_city().legacy_dir / "signals.geojson")
    corridor = corridor_from_points("BLR-C1", "Murphy Rd to Old Madras Rd",
                                    WAYPOINTS, inv, lanes=2,
                                    detour_factor=1.05)
    net = build_network(corridor, OUT)
    rou = build_demand(len(corridor.junctions), OUT,
                       main_nb_vph=args.main_nb, main_sb_vph=args.main_sb,
                       cross_vph=args.cross, demand_end_s=args.end)

    binary = "sumo-gui" if args.gui else "sumo"
    cmd = [binary, "-n", str(net), "-r", str(rou), "--no-step-log",
           "--duration-log.disable", "--time-to-teleport", "600",
           "--seed", "42", "--start"]
    if args.gui:
        cmd += ["--delay", "80", "--quit-on-end"]
    traci.start(cmd)

    fleet = Fleet(audit=AuditLog(OUT / "audit_interactive.jsonl"))
    ids = []
    for i, j in enumerate(corridor.junctions, start=1):
        fleet.register(SumoController(j.junction_id, sumo_tls_id=f"J{i}",
                                      movement_link_map=movement_link_map(f"J{i}"),
                                      connection=traci))
        ids.append((j.junction_id, f"J{i}"))

    base_plans = make_plans(corridor)
    scenario = apply_scenario(fleet, corridor, base_plans,
                              "uncoordinated", args.design_speed)

    srv = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print(f"control panel -> http://localhost:{args.port}"
          f"   (sumo-gui window is the map; press its play button "
          f"if paused, use the delay slider to slow it down)")

    # incoming main edges per junction, for live queue readout
    q_edges = {jid: [f"main_nb_{i-1}", f"main_sb_{i}"]
               for i, (jid, _) in enumerate(ids, start=1)}

    try:
        step = 0
        while traci.simulation.getMinExpectedNumber() > 0:
            # consume operator commands
            while not CMDS.empty():
                c = CMDS.get()
                act = c.get("action")
                if act in ("greenwave", "uncoordinated"):
                    scenario = apply_scenario(
                        fleet, corridor, base_plans, act,
                        float(c.get("speed") or args.design_speed))
                elif act == "degrade" and c.get("junction"):
                    fleet.controller(c["junction"]).command_degrade(
                        DegradedMode.FLASHING_AMBER, "panel operator")
                elif act == "restore" and c.get("junction"):
                    fleet.controller(c["junction"]).request_restore(
                        "panel operator")
            traci.simulationStep()
            if args.step_delay:
                time.sleep(args.step_delay)
            step += 1
            if step % 10 == 0:
                juncs = []
                for jid, tls in ids:
                    st = fleet.controller(jid).get_status()
                    qn = sum(traci.edge.getLastStepHaltingNumber(e)
                             for e in q_edges[jid])
                    juncs.append({"id": jid, "mode": st.mode.name,
                                  "rung": int(st.mode), "queue": qn})
                with STATE["lock"]:
                    STATE["data"] = {
                        "sim_time": int(traci.simulation.getTime()),
                        "scenario": scenario,
                        "vehicles": traci.vehicle.getIDCount(),
                        "junctions": juncs,
                    }
    finally:
        srv.shutdown()
        traci.close()


if __name__ == "__main__":
    main()
