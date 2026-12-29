"""Baseline vs. green-wave experiment on the digital twin.

The point of this script is not just numbers -- it is that the SUMO
twin is driven through the SAME path real hardware will be:

    engine -> TimingPlan (validated) -> Fleet.rollout -> SumoController
    -> field device (SUMO), with the audit trail recording every push.

Scenarios (identical demand, identical Webster plans):
  A  uncoordinated : all offsets 0 (signals in lockstep -- the classic
                     naive fixed-time deployment)
  B  green wave    : offsets from engine.coordinate at design speed

Metrics from tripinfo: mean travel time, time loss, waiting time --
for corridor vehicles (coordinated direction) and for cross traffic
separately, because a green wave that helps the main road by strangling
side roads is not a win; the report must show both.

Run:  python sim/run_experiment.py            (from repo root)
"""
from __future__ import annotations

import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from sccp.city import get_city  # noqa: E402

import traci  # noqa: E402

from sccp.audit.log import AuditLog                       # noqa: E402
from sccp.engine import StageDemand, coordinate, webster_plan  # noqa: E402
from sccp.hal.fleet import Fleet                          # noqa: E402
from sccp.hal.sumo import SumoController                  # noqa: E402
from sccp.models import (ConflictMatrix, Movement,        # noqa: E402
                         SafetyEnvelope)
from sccp.network.loader import (corridor_from_points,    # noqa: E402
                                 load_signals_geojson)
from sccp.demo import (DESIGN_SPEED_KMPH, WAYPOINTS,     # noqa: E402,F401
                       make_plans)
from sim.build_demand import build as build_demand        # noqa: E402
from sim.build_network import build as build_network      # noqa: E402

SIM_END_S = 4500          # demand stops at 3600; let the network drain
OUT = ROOT / "sim" / "out"


# ---------------------------------------------------------------------- #
def movement_link_map(tls_id: str) -> dict[str, list[int]]:
    """Map movement ids to SUMO link indices by inspecting the network.
    Only THROUGH links are mapped; turn links stay red (unused by the
    experiment's demand)."""
    m: dict[str, list[int]] = {"NB_TH": [], "SB_TH": [], "EB_TH": [], "WB_TH": []}
    links = traci.trafficlight.getControlledLinks(tls_id)
    for idx, conns in enumerate(links):
        if not conns:
            continue
        in_lane, out_lane, _ = conns[0]
        ie, oe = in_lane.rsplit("_", 1)[0], out_lane.rsplit("_", 1)[0]
        if ie.startswith("main_nb") and oe.startswith("main_nb"):
            m["NB_TH"].append(idx)
        elif ie.startswith("main_sb") and oe.startswith("main_sb"):
            m["SB_TH"].append(idx)
        elif "_s_in" in ie and "_n_out" in oe:
            m["EB_TH"].append(idx)
        elif "_n_in" in ie and "_s_out" in oe:
            m["WB_TH"].append(idx)
    return m


def run_scenario(name: str, net: Path, rou: Path, plans: dict,
                 corridor) -> dict:
    trip = OUT / f"tripinfo_{name}.xml"
    traci.start(["sumo", "-n", str(net), "-r", str(rou),
                 "--tripinfo-output", str(trip),
                 "--no-step-log", "--duration-log.disable",
                 "--time-to-teleport", "600", "--seed", "42"])
    try:
        audit = AuditLog(OUT / f"audit_{name}.jsonl")
        fleet = Fleet(audit=audit)
        for i, j in enumerate(corridor.junctions, start=1):
            fleet.register(SumoController(
                j.junction_id, sumo_tls_id=f"J{i}",
                movement_link_map=movement_link_map(f"J{i}"),
                connection=traci))
        results = fleet.rollout(list(plans.values()), actor=f"exp:{name}")
        assert all(r.ok for r in results), \
            [r.error for r in results if not r.ok]

        while traci.simulation.getTime() < SIM_END_S and \
                traci.simulation.getMinExpectedNumber() > 0:
            traci.simulationStep()
        chain_ok = audit.verify_chain()
    finally:
        traci.close()

    # ---- metrics ------------------------------------------------------ #
    groups = {"corridor(main_nb)": [], "opposing(main_sb)": [], "cross": []}
    for ti in ET.parse(trip).getroot().iter("tripinfo"):
        vid = ti.get("id")
        rec = {k: float(ti.get(k)) for k in
               ("duration", "waitingTime", "timeLoss")}
        if vid.startswith("main_nb"):
            groups["corridor(main_nb)"].append(rec)
        elif vid.startswith("main_sb"):
            groups["opposing(main_sb)"].append(rec)
        else:
            groups["cross"].append(rec)

    summary = {"scenario": name, "audit_chain_valid": chain_ok}
    for g, recs in groups.items():
        n = len(recs)
        summary[g] = {
            "n": n,
            "mean_travel_s": round(sum(r["duration"] for r in recs) / n, 1),
            "mean_waiting_s": round(sum(r["waitingTime"] for r in recs) / n, 1),
            "mean_timeloss_s": round(sum(r["timeLoss"] for r in recs) / n, 1),
        } if n else {"n": 0}
    return summary


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    inv = load_signals_geojson(get_city().legacy_dir / "signals.geojson")
    corridor = corridor_from_points("BLR-C1", "Murphy Rd to Old Madras Rd",
                                    WAYPOINTS, inv, lanes=2,
                                    detour_factor=1.05)
    net = build_network(corridor, OUT)
    rou = build_demand(len(corridor.junctions), OUT)

    plans = make_plans(corridor)
    cycle = next(iter(plans.values())).cycle_s
    print(f"corridor: {corridor.length_m:.0f} m, {len(corridor.junctions)} "
          f"signals, common cycle {cycle:.1f}s")

    # Scenario A: uncoordinated (all offsets zero)
    plans_a = {k: p.model_copy(deep=True) for k, p in plans.items()}
    for p in plans_a.values():
        p.offset_s = 0.0
    a = run_scenario("uncoordinated", net, rou, plans_a, corridor)

    # Scenario B: green wave
    plans_b = {k: p.model_copy(deep=True) for k, p in plans.items()}
    res = coordinate(corridor, plans_b, DESIGN_SPEED_KMPH)
    print(f"green wave offsets: "
          f"{ {k: v for k, v in res.offsets_s.items()} }")
    b = run_scenario("greenwave", net, rou, plans_b, corridor)

    # ---- report -------------------------------------------------------- #
    print(f"\n{'':24s}{'uncoordinated':>16s}{'green wave':>14s}{'delta':>10s}")
    for grp in ("corridor(main_nb)", "opposing(main_sb)", "cross"):
        for metric in ("mean_travel_s", "mean_waiting_s", "mean_timeloss_s"):
            va, vb = a[grp][metric], b[grp][metric]
            d = vb - va
            print(f"{grp + ' ' + metric.replace('mean_', ''):38s}"
                  f"{va:>10.1f}{vb:>14.1f}{d:>+10.1f}")
        print()

    veh_hours_saved = ((a["corridor(main_nb)"]["mean_timeloss_s"]
                        - b["corridor(main_nb)"]["mean_timeloss_s"])
                       * a["corridor(main_nb)"]["n"] / 3600.0)
    print(f"corridor vehicle-hours of delay saved (this demand hour): "
          f"{veh_hours_saved:.1f}")
    (OUT / "results.json").write_text(json.dumps(
        {"uncoordinated": a, "greenwave": b,
         "corridor_veh_hours_saved": round(veh_hours_saved, 2)}, indent=2))
    print(f"\nfull results -> {OUT / 'results.json'}")


if __name__ == "__main__":
    main()
