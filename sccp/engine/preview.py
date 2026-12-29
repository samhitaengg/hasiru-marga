"""What a green corridor does to the road, before anyone approves it.

A per-second fluid queue at each signal, run twice for the same window:
once with the normal timing plan, once with the hold. Two flows meet at
every signal: the corridor's own (main) and the side street's (cross).

    queue  += arrivals            (veh/s, constant over the window)
    queue  -= min(queue, sat)     (only while that flow has green)

Delay is the area under the queue. A probe vehicle also drives the
whole corridor at the design speed, stopping at each red.

This is a queue model with placeholder demand. It is NOT a microscopic
simulation: no lane changing, no turning movements, no two-wheelers
filtering through. It answers "roughly how big is the trade", and the
SUMO twin (sim/) is where the same corridor gets checked at street
level. Every number carries its assumptions in the result.
"""
from __future__ import annotations

from typing import Optional

from ..advisor.signals import stage_green
from ..models.corridor import Corridor
from ..models.hold import GreenHold
from ..models.plan import TimingPlan
from . import hold as hold_eng

DT = 2.0              # seconds per step
CLEAR_S = 6.0          # cross traffic is stopped this long before a window opens


def _main_green(plan: TimingPlan, stage: str, t: float) -> bool:
    g0, g1 = stage_green(plan, stage)
    return g0 <= (t - plan.offset_s) % plan.cycle_s < g1


def _cross_green(plan: TimingPlan, stage: str, t: float) -> bool:
    return not _main_green(plan, stage, t) and (
        (t - plan.offset_s) % plan.cycle_s
        < plan.cycle_s - plan.stages[0].intergreen_s)


def _junction_run(plan: TimingPlan, stage: str, win: Optional[tuple[float, float]],
                  t0: float, t1: float, main_vph: float, cross_vph: float,
                  main_sat: float, cross_sat: float) -> dict:
    qm = qc = dm = dc = 0.0
    peak_c = 0.0
    arr_m, arr_c = main_vph / 3600.0 * DT, cross_vph / 3600.0 * DT
    s_m, s_c = main_sat / 3600.0 * DT, cross_sat / 3600.0 * DT
    clear_at = None
    t = t0
    while t < t1:
        held = win is not None and (win[0] - CLEAR_S) <= t < win[1]
        mg = True if held else _main_green(plan, stage, t)
        cg = False if held else _cross_green(plan, stage, t)
        qm += arr_m
        qc += arr_c
        if mg:
            qm -= min(qm, s_m)
        if cg:
            qc -= min(qc, s_c)
        dm += qm * DT
        dc += qc * DT
        peak_c = max(peak_c, qc)
        if win and t > win[1] and qc < 1.0 and clear_at is None:
            clear_at = t - win[1]
        t += DT
    return {"main_vs": dm, "cross_vs": dc, "peak_cross_q": peak_c,
            "clear_s": clear_at if clear_at is not None else (t1 - (win[1] if win else t0))}


def _probe(corridor: Corridor, plans: dict[str, TimingPlan], hold: GreenHold,
           t_enter: float, use_hold: bool, speed_kmph: float) -> float:
    """Travel time (s) of one vehicle entering at t_enter."""
    v = speed_kmph / 3.6
    js = corridor.junctions if hold.direction > 0 else corridor.junctions[::-1]
    t, pos = t_enter, js[0].dist_from_start_m
    for j in js:
        t += abs(j.dist_from_start_m - pos) / v
        pos = j.dist_from_start_m
        p = plans[j.junction_id]
        win = None
        if use_hold:
            w = hold_eng.windows_at(corridor, hold, j.dist_from_start_m)
            win = next(((a, b) for a, b in w if a - CLEAR_S <= t < b), None)
        if win:
            continue                          # inside the held green
        for _ in range(int(p.cycle_s) + 2):   # wait out the red
            if _main_green(p, j.coordinated_stage_id, t):
                break
            t += 1.0
    return t - t_enter


def preview(corridor: Corridor, plans: dict[str, TimingPlan], hold: GreenHold,
            main_vph: float = 1800.0, cross_vph: float = 450.0,
            window_index: int = 0) -> dict:
    """Run one window of `hold`, with and without it."""
    lanes = corridor.lanes
    main_sat = lanes * corridor.saturation_flow_pcu_hr_lane
    cross_sat = 1650.0
    wins = hold_eng.junction_windows(corridor, hold)
    def run(mv: float, detail: bool):
        tot = {"main_base": 0.0, "main_hold": 0.0, "cross_base": 0.0,
               "cross_hold": 0.0}
        rows = []
        for j in corridor.junctions:
            w = wins[j.junction_id][min(window_index, len(hold.opens) - 1)]
            t0, t1 = w[0] - 900.0, w[1] + hold.recovery_s + 1500.0
            p = plans[j.junction_id]
            stg = j.coordinated_stage_id
            base = _junction_run(p, stg, None, t0, t1, mv, cross_vph,
                                 main_sat, cross_sat)
            held = _junction_run(p, stg, w, t0, t1, mv, cross_vph,
                                 main_sat, cross_sat)
            tot["main_base"] += base["main_vs"]
            tot["main_hold"] += held["main_vs"]
            tot["cross_base"] += base["cross_vs"]
            tot["cross_hold"] += held["cross_vs"]
            if detail:
                rows.append({"junction_id": j.junction_id, "name": j.name,
                             "cross_peak_queue_veh": round(held["peak_cross_q"]),
                             "cross_peak_queue_normal_veh": round(base["peak_cross_q"]),
                             "cross_clear_s": round(held["clear_s"]),
                             "cross_extra_delay_veh_h": round(
                                 (held["cross_vs"] - base["cross_vs"]) / 3600.0, 2),
                             "main_saved_veh_h": round(
                                 (base["main_vs"] - held["main_vs"]) / 3600.0, 2)})
        return tot, rows

    tot, rows = run(main_vph, True)
    n = len(hold.opens)
    sens = []
    for mv in (1000.0, 1500.0, 2000.0, 2500.0):
        tt, _ = run(mv, False)
        sens.append({"main_vph": mv, "net_veh_h_per_day": round(
            n * ((tt["main_base"] - tt["main_hold"])
                 - (tt["cross_hold"] - tt["cross_base"])) / 3600.0, 1)})
    t_in = hold.opens_s[min(window_index, len(hold.opens) - 1)] + 60.0
    # Normal running: a speed-matched wave over kilometres does not hold in
    # real traffic (queues, buses, two-wheelers), so the baseline probe
    # meets each signal at its own timing with no offset benefit.
    plain = {k: v.model_copy(update={"offset_s": 0.0}) for k, v in plans.items()}
    base_tt = _probe(corridor, plain, hold, t_in, False, hold.design_speed_kmph)
    hold_tt = _probe(corridor, plain, hold, t_in, True, hold.design_speed_kmph)
    saved = (tot["main_base"] - tot["main_hold"]) / 3600.0
    lost = (tot["cross_hold"] - tot["cross_base"]) / 3600.0
    worst = max(rows, key=lambda r: r["cross_peak_queue_veh"])
    return {
        "windows_per_day": n,
        "per_window": {"main_saved_veh_h": round(saved, 1),
                       "cross_lost_veh_h": round(lost, 1),
                       "net_veh_h": round(saved - lost, 1)},
        "per_day": {"main_saved_veh_h": round(saved * n, 1),
                    "cross_lost_veh_h": round(lost * n, 1),
                    "net_veh_h": round((saved - lost) * n, 1)},
        "probe": {"normal_s": round(base_tt), "with_hold_s": round(hold_tt),
                  "saved_s": round(base_tt - hold_tt),
                  "length_m": round(corridor.junctions[-1].dist_from_start_m
                                    - corridor.junctions[0].dist_from_start_m)},
        "worst_junction": {"name": worst["name"], "id": worst["junction_id"],
                           "peak_queue_veh": worst["cross_peak_queue_veh"],
                           "clear_s": worst["cross_clear_s"]},
        "junctions": rows,
        "sensitivity": sens,
        "assumptions": {
            "main_vph": main_vph, "cross_vph": cross_vph,
            "main_sat_vph": main_sat, "cross_sat_vph": cross_sat,
            "model": "per-second fluid queue; placeholder demand",
            "not_modelled": ["turning movements", "pedestrian phases",
                             "queue spill-back into the previous junction",
                             "lane changing and two-wheeler filtering"],
        },
    }
