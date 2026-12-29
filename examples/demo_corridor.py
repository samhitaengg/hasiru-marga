"""End-to-end demo on REAL Bengaluru data.

Pipeline: load 1,306 OSM signals -> build a corridor from the waypoints
used in green_signal_sim1.py -> Webster plans per junction -> green-wave
offsets -> capacity-sized published window -> rollout to a mock fleet
(one junction deliberately misbehaving) -> day-over-day window
adaptation -> audit chain verification.

Run:  python examples/demo_corridor.py
"""
import sys
from datetime import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sccp.audit.log import AuditLog
from sccp.engine import (StageDemand, adapt_window, coordinate, size_window,
                         webster_plan)
from sccp.hal import Fleet, MockController
from sccp.models import (ConflictMatrix, GreenWindow, Movement,
                         SafetyEnvelope)
from sccp.network.loader import corridor_from_points, load_signals_geojson

DATA = Path(__file__).resolve().parents[1] / "cities" / "bengaluru" / "legacy" / "signals.geojson"

# Waypoints from green_signal_sim1.py, route 1 + 4 (the N-S spine).
WAYPOINTS = [
    (12.9859511, 77.5793248),
    (12.9677108, 77.5898673),
    (12.9615523, 77.5888332),
    (12.9589238, 77.5827935),
]

def main() -> None:
    inv = load_signals_geojson(DATA)
    print(f"signal inventory: {len(inv)} OSM signal/junction points "
          f"({len(inv.named())} named)")

    corridor = corridor_from_points(
        "BLR-C1", "Majestic south spine", WAYPOINTS, inv, lanes=2)
    print(f"\ncorridor {corridor.id}: {len(corridor.junctions)} junctions, "
          f"{corridor.length_m:.0f} m along-road (approx)")
    for j in corridor.junctions:
        print(f"  {j.dist_from_start_m:7.0f} m  {j.junction_id:18s} {j.name}")

    # --- per-junction Webster plans from (placeholder) peak counts ------
    movements = [Movement(id="NB_TH", approach_bearing_deg=180, lanes=2),
                 Movement(id="SB_TH", approach_bearing_deg=0, lanes=2),
                 Movement(id="EB_TH", approach_bearing_deg=270),
                 Movement(id="WB_TH", approach_bearing_deg=90)]
    counts = {j.junction_id: (950.0, 420.0) for j in corridor.junctions}

    plans = {}
    conflicts = ConflictMatrix.standard_crossroads()
    for jid, (q_main, q_cross) in counts.items():
        plans[jid] = webster_plan(
            jid, movements,
            [StageDemand("S1", ["NB_TH", "SB_TH"], q_main, 2 * 1650.0),
             StageDemand("S2", ["EB_TH", "WB_TH"], q_cross, 1650.0)],
            conflicts=conflicts)

    # Coordination requires one shared cycle: adopt the critical junction's.
    common = max(p.cycle_s for p in plans.values())
    for jid in plans:
        if plans[jid].cycle_s != common:
            slack = common - plans[jid].cycle_s
            plans[jid].stages[0].green_s += slack  # give slack to main road
            plans[jid] = plans[jid].model_copy(
                update={"cycle_s": common})
    print(f"\nWebster plans -> common cycle {common:.1f}s")
    for jid, p in plans.items():
        gs = ", ".join(f"{s.id}:{s.green_s:.0f}s" for s in p.stages)
        print(f"  {jid:18s} {gs}")

    # --- green wave ------------------------------------------------------
    res = coordinate(corridor, plans, design_speed_kmph=40.0)
    print(f"\ngreen wave @ {res.design_speed_kmph:.0f} km/h: "
          f"end-to-end {res.travel_time_end_to_end_s:.0f}s, "
          f"bandwidth {res.bandwidth_s:.0f}s")
    for jid, off in res.offsets_s.items():
        print(f"  {jid:18s} offset {off:6.1f}s")
    v = res.design_speed_kmph / 3.6
    ok = all(plans[j.junction_id].green_at(j.dist_from_start_m / v, "S1")
             for j in corridor.junctions)
    print(f"  wave check: vehicle at design speed meets green at all "
          f"junctions -> {ok}")

    # --- published, capacity-bounded window ------------------------------
    g = min(s.green_s for p in plans.values() for s in p.stages
            if s.id == "S1")
    window = size_window(
        corridor,
        GreenWindow(corridor_id=corridor.id, start=time(7, 30),
                    end=time(8, 0), design_speed_kmph=40.0, cycle_s=common),
        coordinated_green_s=g)
    print(f"\npublished window 07:30-08:00 @ 40 km/h")
    print(f"  theoretical capacity {window.theoretical_capacity_pcu:.0f} PCU, "
          f"advertised {window.advertised_capacity_pcu:.0f} PCU")

    # --- rollout to the fleet (one flaky junction) ------------------------
    audit = AuditLog()
    fleet = Fleet(audit=audit)
    for i, j in enumerate(corridor.junctions):
        env = SafetyEnvelope(min_green_s=40) if i == 2 else SafetyEnvelope()
        fleet.register(MockController(j.junction_id, field_envelope=env))
    print("\nrollout:")
    for r in fleet.rollout(list(plans.values()), actor="demo"):
        mark = "ACK " if r.ok else "REJ "
        print(f"  {mark} {r.junction_id:18s} "
              f"{r.checksum or r.error}")

    modes = fleet.sweep()
    print("fleet modes:", {k: v.name for k, v in modes.items()})

    # --- day-over-day adaptation ------------------------------------------
    print("\nwindow adaptation:")
    nxt = adapt_window(window, observed_inflow_pcu=0.97
                       * window.advertised_capacity_pcu)
    print(f"  saturated day  -> next window ends {nxt.end} ({nxt.notes})")
    nxt = adapt_window(window, observed_inflow_pcu=0.30
                       * window.advertised_capacity_pcu)
    print(f"  quiet day      -> next window ends {nxt.end} ({nxt.notes})")

    print(f"\naudit chain valid: {audit.verify_chain()} "
          f"({len(audit.tail(1000))} records)")


if __name__ == "__main__":
    main()
