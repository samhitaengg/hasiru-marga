"""Does the queue model's trade survive a microscopic simulation?

Same corridor as the console (default MAJ-KRP: 35 signals, ~14 km), same
window, same demand as the preview model, run twice in SUMO:
  A  normal running (plans as published, offsets 0)
  B  the held green, driven through SumoController.schedule_hold
and compare vehicle-hours of delay, the side-street queues, and a probe
vehicle that follows the speed advice (35 km/h).

Geometry is the twin's: a straight road with true along-road distances
(sim/build_network.py). Curvature and turn movements are not in it.

    python sim/run_hold_experiment.py [CORRIDOR_ID] [--main 1800] [--cross 450]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time as _time
import xml.etree.ElementTree as ET
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from sccp.city import get_city  # noqa: E402
city = get_city()

import sumolib  # noqa: E402

os.environ["PATH"] = str(Path(sumolib.checkBinary("sumo")).parent) + os.pathsep + os.environ["PATH"]
import traci  # noqa: E402

from sccp.engine import hold as hold_eng                  # noqa: E402
from sccp.engine.preview import preview                   # noqa: E402
from sccp.hal.sumo import SumoController                  # noqa: E402
from sccp.models.hold import GreenHold                    # noqa: E402
from sim.build_demand import build as build_demand        # noqa: E402
from sim.build_network import build as build_network      # noqa: E402
from sim.run_experiment import movement_link_map          # noqa: E402
from datetime import time                                 # noqa: E402

OPEN_S = 1500.0          # first signal opens here; roads are loaded by then
LEN_S = 600.0
DEMAND_END = 4800
SIM_END = 8000


REC_DT = 2          # seconds between recorded frames
REC_T0, REC_T1 = int(OPEN_S) - 90, 3900


def _capture(xs: list[float], ids: dict, ctrls: list) -> dict:
    import bisect
    nb, sb, cr, probe = [], [], [], -1
    hm = hc = 0
    for vid in traci.vehicle.getIDList():
        x, y = traci.vehicle.getPosition(vid)
        stopped = traci.vehicle.getSpeed(vid) < 0.2
        k = ids.setdefault(vid, len(ids))
        if vid == "probe_x":
            probe = round(x)
        elif vid.startswith("main_nb"):
            nb += [k, round(x)]
            hm += stopped
        elif vid.startswith("main_sb"):
            sb += [k, round(x)]
            hm += stopped
        else:
            i = bisect.bisect_left(xs, x)
            if i and (i == len(xs) or x - xs[i - 1] < xs[i] - x):
                i -= 1
            cr += [k, i, round(y)]
            hc += stopped
    sig, mq = [], 0
    for i, ctl in enumerate(ctrls):
        st = traci.trafficlight.getRedYellowGreenState(ctl.tls_id)
        for m in ("NB_TH", "EB_TH"):
            ch = st[ctl.link_map[m][0]]
            sig.append("2" if ch in "Gg" else "1" if ch in "yY" else "0")
        mq = max(mq, traci.edge.getLastStepHaltingNumber(f"c{i + 1}_s_in")
                 + traci.edge.getLastStepHaltingNumber(f"c{i + 1}_n_in"))
    return {"t": int(traci.simulation.getTime()), "nb": nb, "sb": sb,
            "cr": cr, "p": probe, "s": "".join(sig), "h": [hm, hc, mq]}


def _watch_step(watch: dict, now: float, c) -> None:
    """Fast-forward to just before the window, then run at `speed`x real
    time (one simulated second per 1/speed wall seconds)."""
    gui = watch.get("binary") != "sumo"
    if now == OPEN_S - 60 and gui:
        x0 = c.junctions[0].dist_from_start_m
        try:
            traci.gui.setBoundary("View #0", x0 - 400, -250, x0 + 1200, 250)
        except Exception:
            pass                       # the view is a convenience only
    if now >= OPEN_S - 60:
        _time.sleep(1.0 / watch["speed"])


def run(args) -> dict:
    name, net, rou, hold_on, cid, spec = args
    from sccp.ops.build import build_record
    from sccp.ops.build import DEMO_PATHS
    nm, a, b, _ = DEMO_PATHS[cid]
    rec = build_record(cid, nm, a, b, "sim")
    c, plans = rec.corridor, rec.plans
    out = ROOT / "sim" / "out_hold"
    trip = out / f"tripinfo_{name}.xml"
    watch = spec if (spec and "speed" in spec) else {}
    recording = bool(spec and spec.get("record"))
    binary = watch.get("binary") or ("sumo-gui" if watch else "sumo")
    cmd = [sumolib.checkBinary(binary), "-n", str(net), "-r", str(rou),
           "--tripinfo-output", str(trip), "--no-step-log", "--no-warnings",
           "--duration-log.disable", "--time-to-teleport", "900",
           "--seed", "42"]
    if watch and binary == "sumo-gui":
        cmd += ["--start", "--quit-on-end", "--delay", "0",
                "--window-size", "900,700",
                "--window-pos", "960,0" if name == "hold" else "0,0"]
    traci.start(cmd, label=name)
    try:
        ctrls = []
        for i, j in enumerate(c.junctions, start=1):
            ctl = SumoController(j.junction_id, f"J{i}",
                                 movement_link_map(f"J{i}"), connection=traci)
            p = plans[j.junction_id].model_copy(update={"offset_s": 0.0})
            ctl.push_plan(p)
            ctrls.append(ctl)
        if hold_on:
            h = GreenHold(corridor_id=cid, direction=1, length_s=LEN_S,
                          design_speed_kmph=35.0,
                          opens=[time(0, 0)], approved_by="sim")
            for j, ctl in zip(c.junctions, ctrls):
                off = hold_eng.offset_s(c, h, j.dist_from_start_m)
                ctl.schedule_hold(OPEN_S + off, OPEN_S + off + LEN_S,
                                  ["NB_TH", "SB_TH"], ["EB_TH", "WB_TH"])
        traci.route.add("probe_r", [f"main_nb_{k}" for k in range(len(c.junctions) + 1)])
        probe_at, probe_done = OPEN_S + 60, False
        peak, worst = {}, {}
        frames, ids = [], {}
        xs = [j.dist_from_start_m for j in c.junctions]
        t_end_probe = None
        while traci.simulation.getTime() < SIM_END and (
                traci.simulation.getMinExpectedNumber() > 0
                or traci.simulation.getTime() < DEMAND_END):
            traci.simulationStep()
            now = traci.simulation.getTime()
            if watch:
                _watch_step(watch, now, c)
            if recording and REC_T0 <= now <= REC_T1 and (now - REC_T0) % REC_DT == 0:
                frames.append(_capture(xs, ids, ctrls))
            for ctl in ctrls:
                ctl.tick(now)
            if not probe_done and now >= probe_at:
                traci.vehicle.add("probe_x", "probe_r", typeID="probe",
                                  departSpeed="max")
                traci.vehicle.setMaxSpeed("probe_x", 35 / 3.6)
                probe_done = True
                if watch and watch.get("binary") != "sumo":
                    try:
                        traci.gui.trackVehicle("View #0", "probe_x")
                        traci.gui.setZoom("View #0", 2500)
                    except Exception:
                        pass
            if int(now) % 10 == 0:
                for i in range(1, len(c.junctions) + 1):
                    q = (traci.edge.getLastStepHaltingNumber(f"c{i}_s_in")
                         + traci.edge.getLastStepHaltingNumber(f"c{i}_n_in"))
                    if q > peak.get(i, 0):
                        peak[i] = q
    finally:
        traci.close()
    groups = {"main_nb": [], "main_sb": [], "cross": []}
    probe = None
    for ti in ET.parse(trip).getroot().iter("tripinfo"):
        vid = ti.get("id")
        rec_ = {k: float(ti.get(k)) for k in ("duration", "waitingTime", "timeLoss", "depart")}
        if vid == "probe_x":
            probe = rec_
        elif vid.startswith("main_nb"):
            groups["main_nb"].append(rec_)
        elif vid.startswith("main_sb"):
            groups["main_sb"].append(rec_)
        else:
            groups["cross"].append(rec_)
    res = {"name": name, "probe": probe, "frames": frames,
           "peak_cross_queue": {str(k): v for k, v in peak.items()}}
    for g, rs in groups.items():
        res[g] = {"n": len(rs),
                  "timeloss_veh_h": round(sum(r["timeLoss"] for r in rs) / 3600, 1),
                  "mean_timeloss_s": round(sum(r["timeLoss"] for r in rs) / max(1, len(rs)), 1),
                  "max_wait_s": round(max((r["waitingTime"] for r in rs), default=0))}
    return res


def pack_frames(frames: list[dict]) -> dict:
    """Per-vehicle tracks instead of per-frame lists: a car's position
    changes by a few metres a frame, so deltas compress about 15x better.
        nb/sb: [first_frame, x0, dx1, dx2, ...]
        cr:    [junction, first_frame, y0, dy1, dy2, ...]"""
    tr: dict[int, list] = {}
    for f, fr in enumerate(frames):
        seen = []
        for key, step in (("nb", 2), ("sb", 2), ("cr", 3)):
            a = fr[key]
            for i in range(0, len(a), step):
                k = a[i]
                if key == "cr":
                    pos, extra = a[i + 2], a[i + 1]
                else:
                    pos, extra = a[i + 1], None
                t = tr.get(k)
                if t is None:
                    tr[k] = t = {"kind": key, "j": extra, "f0": f, "v": []}
                while t["f0"] + len(t["v"]) < f:      # a missed frame: hold
                    t["v"].append(t["v"][-1])
                t["v"].append(pos)
    out = {"nb": [], "sb": [], "cr": []}
    for t in tr.values():
        v = t["v"]
        d = [v[0]] + [b - a for a, b in zip(v, v[1:])]
        row = ([t["j"]] if t["kind"] == "cr" else []) + [t["f0"]] + d
        out[t["kind"]].append(row)
    return {"tracks": out, "p": [fr["p"] for fr in frames],
            "s": [fr["s"] for fr in frames], "h": [fr["h"] for fr in frames]}


def _write_replay(ns, rec, A, B) -> None:
    import gzip
    c = rec.corridor
    h = GreenHold(corridor_id=ns.corridor, direction=1, length_s=LEN_S,
                  opens=[time(0, 0)], approved_by="sim")
    pts, cum = [], []
    for p, d in zip(c.path, c.path_cum_m):
        if not cum or d - cum[-1] >= 10:
            pts.append([round(p[0], 6), round(p[1], 6)])
            cum.append(round(d, 1))
    probe = lambda r: r["probe"]["duration"] if r["probe"] else None
    meta = {
        "corridor": ns.corridor, "name": rec.name, "dt": REC_DT,
        "city": city.name, "drive_side": city.drive_side,
        "t0": REC_T0, "t1": REC_T1, "open_s": OPEN_S, "len_s": LEN_S,
        "main_vph": ns.main, "cross_vph": ns.cross,
        "path": pts, "cum": cum,
        "junctions": [{"name": j.name, "lat": j.lat, "lon": j.lon,
                       "along": j.dist_from_start_m,
                       "win": [OPEN_S + hold_eng.offset_s(c, h, j.dist_from_start_m),
                               OPEN_S + hold_eng.offset_s(c, h, j.dist_from_start_m) + LEN_S]}
                      for j in c.junctions],
        "probe_depart": OPEN_S + 60,
        "summary": {"probe_normal_s": probe(A), "probe_hold_s": probe(B),
                    "normal": {k: A[k] for k in ("main_nb", "main_sb", "cross")},
                    "hold": {k: B[k] for k in ("main_nb", "main_sb", "cross")}},
        "normal": pack_frames(A["frames"]), "hold": pack_frames(B["frames"]),
        "frames": len(A["frames"])}
    out = city.replays_dir / f"replay_{ns.corridor}.json.gz"
    out.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(out, "wt", encoding="utf-8", compresslevel=9) as f:
        json.dump(meta, f, separators=(",", ":"))
    print(f"replay -> {out} ({out.stat().st_size / 1e6:.1f} MB, "
          f"{len(A['frames'])} frames per case)")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("corridor", nargs="?", default="MAJ-KRP")
    ap.add_argument("--main", type=float, default=1800)
    ap.add_argument("--cross", type=float, default=450)
    ap.add_argument("--watch", action="store_true",
                    help="open two SUMO windows (normal | hold) side by side")
    ap.add_argument("--speed", type=float, default=5.0,
                    help="watch speed: 1 = real time, 2, 5, 10 ... (default 5)")
    ap.add_argument("--record", action="store_true",
                    help="write cities/<id>/replays/replay_<corridor>.json.gz for the /compare page")
    ap.add_argument("--headless-test", action="store_true", help=argparse.SUPPRESS)
    ns = ap.parse_args()
    from sccp.ops.build import DEMO_PATHS, build_record
    nm, a, b, _ = DEMO_PATHS[ns.corridor]
    rec = build_record(ns.corridor, nm, a, b, "sim")
    out = ROOT / "sim" / "out_hold"
    out.mkdir(parents=True, exist_ok=True)
    net = build_network(rec.corridor, out)
    n = len(rec.corridor.junctions)
    rou = build_demand(n, out, main_nb_vph=ns.main, main_sb_vph=ns.main * 0.5,
                       cross_vph=ns.cross / 2, demand_end_s=DEMAND_END)
    spec = None
    if ns.watch:
        spec = {"speed": ns.speed}
        if ns.headless_test:
            spec["binary"] = "sumo"
        print(f"watching at {ns.speed:g}x: fast-forward to the window, then "
              f"two windows (left normal, right hold). The probe is the "
              f"cyan car; the view follows it.")
    if ns.record:
        spec = dict(spec or {}, record=True)
    jobs = [("normal", net, rou, False, ns.corridor, spec),
            ("hold", net, rou, True, ns.corridor, spec)]
    with ProcessPoolExecutor(2) as ex:
        A, B = list(ex.map(run, jobs))
    if ns.record:
        _write_replay(ns, rec, A, B)
    for r_ in (A, B):
        r_.pop("frames", None)
    h = GreenHold(corridor_id=ns.corridor, direction=1, opens=[time(7, 30)])
    pv = preview(rec.corridor, rec.plans, h, main_vph=ns.main, cross_vph=ns.cross)
    rep = {"corridor": ns.corridor, "main_vph": ns.main, "cross_vph": ns.cross,
           "normal": A, "hold": B, "queue_model_per_window": pv["per_window"],
           "queue_model_probe": pv["probe"],
           "queue_model_worst": pv["worst_junction"]}
    d = {g: round(B[g]["timeloss_veh_h"] - A[g]["timeloss_veh_h"], 1)
         for g in ("main_nb", "main_sb", "cross")}
    rep["sumo_delta_veh_h"] = d
    rep["sumo_net_veh_h"] = round(-sum(d.values()), 1)
    rep["sumo_peak_queue_normal"] = max(A["peak_cross_queue"].values())
    rep["sumo_peak_queue_hold"] = max(B["peak_cross_queue"].values())
    (out / "results.json").write_text(json.dumps(rep, indent=2))
    print(json.dumps(rep, indent=2))


if __name__ == "__main__":
    main()
