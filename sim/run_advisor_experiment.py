"""Does the trip advisor work? Two experiments on the digital twin.

A. BEST START TIME (minutes scale)
   Demand ramps through a peak. For every 5-minute departure slot we
   compare the advisor's PREDICTED corridor travel time against what
   vehicles departing in that slot actually experienced in SUMO. The
   advisor is only useful if its ranking of slots matches reality.

B. SPEED ADVICE (seconds scale)
   Identical probe cars drive the corridor in both directions under the
   green-wave plan, three ways:
     none         -- leave whenever, drive normally
     start        -- leave at the advised second (catch the wave)
     start+speed  -- as above, and follow speed advice en route
   Paired runs: same seed, same background traffic, same probes.
   The opposing direction has NO wave, so it shows what speed advice
   alone can do.

Run:  python sim/run_advisor_experiment.py          (from repo root)
"""
from __future__ import annotations

import json
import sys
import xml.etree.ElementTree as ET
from datetime import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from sccp.city import get_city  # noqa: E402

import traci  # noqa: E402

from sccp.advisor import (DemandProfile, TripAdvisor,      # noqa: E402
                          advise, next_green_arrival)
from sccp.advisor.trip import TripMatch                    # noqa: E402
from sccp.audit.log import AuditLog                        # noqa: E402
from sccp.engine import coordinate                         # noqa: E402
from sccp.hal.fleet import Fleet                           # noqa: E402
from sccp.hal.sumo import SumoController                   # noqa: E402
from sccp.models import GreenWindow                        # noqa: E402
from sccp.network.loader import (corridor_from_points,     # noqa: E402
                                 load_signals_geojson)
from sim.build_demand import build as build_demand         # noqa: E402
from sim.build_network import APPROACH, build as build_network  # noqa: E402
from sim.run_experiment import (DESIGN_SPEED_KMPH, WAYPOINTS,   # noqa: E402
                                make_plans, movement_link_map)

OUT = ROOT / "sim" / "out"
V = DESIGN_SPEED_KMPH / 3.6
# veh/h into the coordinated direction, one value per 15 minutes
PEAK_PROFILE = [600, 900, 1300, 1700, 2000, 2000, 1500, 1000, 600, 500]


def start(net: Path, rou: Path, trip: Path) -> None:
    traci.start(["sumo", "-n", str(net), "-r", str(rou),
                 "--tripinfo-output", str(trip), "--no-step-log",
                 "--duration-log.disable", "--no-warnings",
                 "--device.emissions.probability", "1",
                 "--time-to-teleport", "-1", "--seed", "42"])


def make_fleet(corridor, plans, tag: str) -> Fleet:
    fleet = Fleet(audit=AuditLog(OUT / f"audit_{tag}.jsonl"))
    for i, j in enumerate(corridor.junctions, start=1):
        fleet.register(SumoController(
            j.junction_id, sumo_tls_id=f"J{i}",
            movement_link_map=movement_link_map(f"J{i}"), connection=traci))
    res = fleet.rollout(list(plans.values()), actor=f"exp:{tag}")
    assert all(r.ok for r in res), [r.error for r in res if not r.ok]
    return fleet


def tripinfos(path: Path) -> list[dict]:
    out = []
    for ti in ET.parse(path).getroot().iter("tripinfo"):
        em = ti.find("emissions")
        out.append({"id": ti.get("id"),
                    "fuel_ml": (float(em.get("fuel_abs")) / 742.0  # mg petrol
                                if em is not None else 0.0),
                    **{k: float(ti.get(k)) for k in
                       ("depart", "departDelay", "arrival", "duration",
                        "waitingTime", "waitingCount", "timeLoss")}})
    return out


# ====================================================================== #
# A. best start time                                                      #
# ====================================================================== #
def experiment_start_time(corridor, net: Path, plans: dict) -> dict:
    rou = build_demand(len(corridor.junctions), OUT,
                       main_nb_profile=PEAK_PROFILE, name="peak.rou.xml")
    trip = OUT / "tripinfo_peak.xml"
    start(net, rou, trip)
    try:
        make_fleet(corridor, plans, "peak")
        end = 900 * len(PEAK_PROFILE) + 2400
        while traci.simulation.getTime() < end and \
                traci.simulation.getMinExpectedNumber() > 0:
            traci.simulationStep()
    finally:
        traci.close()

    # observed: mean time from INTENDED departure to arrival, per slot
    slots: dict[int, list[float]] = {}
    for r in tripinfos(trip):
        if not r["id"].startswith("main_nb"):
            continue
        intended = r["depart"] - r["departDelay"]
        slots.setdefault(int(intended // 300), []).append(
            r["duration"] + r["departDelay"])
    observed = {k: sum(v) / len(v) for k, v in sorted(slots.items())
                if len(v) >= 5}

    # predicted, by the same advisor the app uses
    g = next(s.green_s for s in next(iter(plans.values())).stages
             if s.id == "S1")
    cycle = next(iter(plans.values())).cycle_s
    window = GreenWindow(corridor_id=corridor.id, start=time(0, 0),
                         end=time(23, 59),
                         design_speed_kmph=DESIGN_SPEED_KMPH,
                         cycle_s=cycle, direction=1)
    flows = PEAK_PROFILE + [0.0] * (96 - len(PEAK_PROFILE))
    match = TripMatch(
        corridor_id=corridor.id, corridor_name=corridor.name, direction=1,
        entry_dist_m=-APPROACH, exit_dist_m=corridor.length_m + APPROACH,
        entry_point=(0, 0), exit_point=(0, 0), access_m=0, egress_m=0,
        signals=[j.junction_id for j in corridor.junctions])

    def predict(sat: float, cruise: float = 0.88) -> dict[int, float]:
        c = corridor.model_copy(update={"saturation_flow_pcu_hr_lane": sat})
        adv = TripAdvisor(
            [c], plans, [window],
            [DemandProfile(corridor_id=c.id, direction=1, flows_vph=flows,
                           source="twin")],
            speed_limit_kmph=DESIGN_SPEED_KMPH, cruise_factor=cruise)
        return {k: adv._evaluate(match, k * 300.0).travel_time_s
                for k in observed}

    def err(pred: dict[int, float]) -> float:
        return sum(abs(pred[k] - observed[k]) for k in observed) / len(observed)

    raw = predict(corridor.saturation_flow_pcu_hr_lane)
    # Two-parameter calibration, exactly what you would do against field
    # travel times: saturation flow and achieved cruise speed.
    best_sat, best_cruise = min(
        ((sat, cr / 100) for sat in range(1400, 2101, 50)
         for cr in range(70, 101, 2)),
        key=lambda p: err(predict(float(p[0]), p[1])))
    cal = predict(float(best_sat), best_cruise)

    def rank_corr(pred: dict[int, float]) -> float:
        ks = list(observed)
        ro = {k: i for i, k in enumerate(sorted(ks, key=observed.get))}
        rp = {k: i for i, k in enumerate(sorted(ks, key=pred.get))}
        n = len(ks)
        return 1 - 6 * sum((ro[k] - rp[k]) ** 2 for k in ks) / (n * (n * n - 1))

    print("\nA. BEST START TIME: predicted vs simulated corridor travel time")
    print(f"   (g={g:.0f}s of C={cycle:.0f}s; demand peaks at "
          f"{max(PEAK_PROFILE)} veh/h)")
    print(f"   {'depart':>7s}{'demand':>8s}{'twin':>8s}"
          f"{'model':>8s}{'calibrated':>12s}")
    for k in observed:
        q = PEAK_PROFILE[min(k * 300 // 900, len(PEAK_PROFILE) - 1)]
        print(f"   {k * 5:>5d}m {q:>7d} {observed[k]:>7.0f}s"
              f"{raw[k]:>7.0f}s{cal[k]:>11.0f}s")
    best_obs = min(observed, key=observed.get)
    worst_obs = max(observed, key=observed.get)
    summary = {
        "slots": len(observed),
        "default_sat_flow": corridor.saturation_flow_pcu_hr_lane,
        "calibrated_sat_flow": best_sat,
        "calibrated_cruise_factor": best_cruise,
        "mean_abs_error_s_default": round(err(raw), 0),
        "mean_abs_error_s_calibrated": round(err(cal), 0),
        "rank_correlation_default": round(rank_corr(raw), 2),
        "rank_correlation_calibrated": round(rank_corr(cal), 2),
        "twin_best_slot_min": best_obs * 5, "twin_worst_slot_min": worst_obs * 5,
        "twin_best_s": round(observed[best_obs]),
        "twin_worst_s": round(observed[worst_obs]),
        "model_pick_slot_min": min(cal, key=cal.get) * 5,
        "model_pick_twin_time_s": round(observed[min(cal, key=cal.get)]),
        "observed": {k * 5: round(v) for k, v in observed.items()},
        "predicted_calibrated": {k * 5: round(v) for k, v in cal.items()},
    }
    print(f"   mean abs error: default sat flow "
          f"{summary['mean_abs_error_s_default']:.0f}s -> calibrated "
          f"({best_sat}/lane, cruise x{best_cruise}) "
          f"{summary['mean_abs_error_s_calibrated']:.0f}s; "
          f"slot rank correlation {summary['rank_correlation_calibrated']}")
    print(f"   twin: worst slot {worst_obs * 5} min = "
          f"{observed[worst_obs]:.0f}s, best = {observed[best_obs]:.0f}s")
    return summary


# ====================================================================== #
# B. start-second + speed advice, probe cars                              #
# ====================================================================== #
def experiment_speed(corridor, net: Path, plans: dict) -> dict:
    rou = build_demand(len(corridor.junctions), OUT)   # steady 700/300/120
    tls_plan = {f"J{i}": (plans[j.junction_id], j)
                for i, j in enumerate(corridor.junctions, start=1)}
    first_nb = plans[corridor.junctions[0].junction_id]
    nominal = list(range(300, 3300, 47))        # 47 s: samples every phase

    def run(mode: str) -> dict:
        trip = OUT / f"tripinfo_probe_{mode}.xml"
        start(net, rou, trip)
        intended: dict[str, float] = {}
        try:
            make_fleet(corridor, plans, f"probe_{mode}")
            for k, t0 in enumerate(nominal):
                t_nb = float(t0)
                if mode != "none":
                    # advised leave time: catch the wave at the first signal
                    t_nb = next_green_arrival(
                        first_nb, "S1", t0 + APPROACH / V,
                        lead_s=8.0, guard_s=3.0) - APPROACH / V
                for d, t in (("nb", t_nb), ("sb", float(t0))):
                    vid = f"probe_{d}_{k}"
                    intended[vid] = float(t0)
                    traci.vehicle.add(vid, f"r_{d}", typeID="probe",
                                      depart=f"{t:.1f}", departLane="best",
                                      departSpeed="max")
            while traci.simulation.getTime() < 4500 and \
                    traci.simulation.getMinExpectedNumber() > 0:
                traci.simulationStep()
                if mode != "start+speed":
                    continue
                now = traci.simulation.getTime()
                for vid in traci.vehicle.getIDList():
                    if not vid.startswith("probe_"):
                        continue
                    nxt = traci.vehicle.getNextTLS(vid)
                    if not nxt:
                        traci.vehicle.setSpeed(vid, -1)
                        continue
                    tls_id, _, dist, _ = nxt[0]
                    plan, _ = tls_plan[tls_id]
                    # queue ahead on my approach (what a detector reports)
                    halted = traci.edge.getLastStepHaltingNumber(
                        traci.vehicle.getRoadID(vid))
                    a = advise(dist, now, plan, "S1", DESIGN_SPEED_KMPH,
                               queue_clear_s=2.0 + 2.0 * halted / 2)
                    if a.action == "ease_off":
                        traci.vehicle.setSpeed(vid, a.advised_speed_kmph / 3.6)
                    else:
                        traci.vehicle.setSpeed(vid, -1)   # drive normally
        finally:
            traci.close()

        out = {}
        for d in ("nb", "sb"):
            rs = [r for r in tripinfos(trip)
                  if r["id"].startswith(f"probe_{d}_")]
            n = len(rs)
            out[d] = {
                "n": n,
                "stops": round(sum(r["waitingCount"] for r in rs) / n, 2),
                "stopped_s": round(sum(r["waitingTime"] for r in rs) / n, 1),
                "drive_s": round(sum(r["duration"] for r in rs) / n, 1),
                # from the moment they WANTED to leave to arrival
                "door_to_door_s": round(sum(
                    r["arrival"] - intended[r["id"]] for r in rs) / n, 1),
                "no_stop_share": round(sum(
                    1 for r in rs if r["waitingCount"] == 0) / n, 2),
                "fuel_ml": round(sum(r["fuel_ml"] for r in rs) / n, 0),
            }
        # everyone else on the corridor: did the probes get in their way?
        bg = [r for r in tripinfos(trip) if r["id"].startswith("main_")]
        out["background_timeloss_s"] = round(
            sum(r["timeLoss"] for r in bg) / len(bg), 1)
        return out

    res = {m: run(m) for m in ("none", "start", "start+speed")}
    print("\nB. START SECOND + SPEED ADVICE: probe cars, mean per trip")
    for d, label in (("nb", "with the wave"), ("sb", "against the wave")):
        print(f"   direction {d} ({label}), n={res['none'][d]['n']}")
        print(f"   {'':14s}{'stops':>7s}{'stopped':>9s}{'driving':>9s}"
              f"{'door-to-door':>14s}{'zero-stop trips':>17s}{'fuel':>8s}")
        for m in res:
            r = res[m][d]
            print(f"   {m:14s}{r['stops']:>7.2f}{r['stopped_s']:>8.1f}s"
                  f"{r['drive_s']:>8.1f}s{r['door_to_door_s']:>13.1f}s"
                  f"{r['no_stop_share']:>16.0%}{r['fuel_ml']:>6.0f}ml")
    print("   other traffic, mean time loss: " + ", ".join(
        f"{m} {res[m]['background_timeloss_s']}s" for m in res))
    return res


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    inv = load_signals_geojson(get_city().legacy_dir / "signals.geojson")
    corridor = corridor_from_points(
        "BLR-C1", "Murphy Rd - Old Madras Rd", WAYPOINTS, inv, lanes=2,
        detour_factor=1.05)
    net = build_network(corridor, OUT)
    plans = make_plans(corridor)
    coordinate(corridor, plans, DESIGN_SPEED_KMPH)

    a = experiment_start_time(corridor, net, plans)
    b = experiment_speed(corridor, net, plans)
    (OUT / "advisor_results.json").write_text(
        json.dumps({"start_time": a, "speed_advice": b}, indent=2))
    print(f"\nfull results -> {OUT / 'advisor_results.json'}")


if __name__ == "__main__":
    main()
