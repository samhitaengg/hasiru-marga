from datetime import time

import pytest

from sccp.advisor import (DemandProfile, TripAdvisor, advise,
                          next_green_arrival, signal_state)
from sccp.engine import coordinate
from sccp.models import (Corridor, CorridorJunction, DegradedMode,
                         GreenWindow, Movement, Stage, TimingPlan)

LIMIT = 40.0


def movements():
    return [Movement(id="NB_TH", approach_bearing_deg=180, lanes=2),
            Movement(id="SB_TH", approach_bearing_deg=0, lanes=2),
            Movement(id="EB_TH", approach_bearing_deg=270),
            Movement(id="WB_TH", approach_bearing_deg=90)]


def plan(jid="J1", offset=0.0):
    return TimingPlan(
        junction_id=jid, movements=movements(),
        stages=[Stage(id="S1", movement_ids=["NB_TH", "SB_TH"], green_s=30),
                Stage(id="S2", movement_ids=["EB_TH", "WB_TH"], green_s=22)],
        cycle_s=60.0, offset_s=offset)   # S1 green [0,30), then 30 s not


def corridor():
    # ~east-west line, 500 m spacing (0.0046 deg lon ~ 500 m at 13 N)
    js = [CorridorJunction(junction_id=f"J{i+1}", name=f"Signal {i+1}",
                           lat=12.98, lon=77.60 + 0.0046 * i,
                           dist_from_start_m=500.0 * i,
                           coordinated_stage_id="S1") for i in range(4)]
    return Corridor(id="C1", name="test", junctions=js, lanes=2)


def advisor(**kw):
    c = corridor()
    plans = {j.junction_id: plan(j.junction_id) for j in c.junctions}
    coordinate(c, plans, LIMIT)
    win = GreenWindow(corridor_id="C1", start=time(7, 0), end=time(10, 0),
                      design_speed_kmph=LIMIT, cycle_s=60.0, direction=1)
    dem = [DemandProfile.typical_arterial("C1", 1),
           DemandProfile.typical_arterial("C1", -1, am_peak_vph=900)]
    return TripAdvisor([c], plans, [win], dem, speed_limit_kmph=LIMIT, **kw)


# ------------------------------ signals -------------------------------- #
def test_signal_state_and_countdown():
    p = plan()
    assert signal_state(p, "S1", 10.0) == ("green", 20.0)
    assert signal_state(p, "S1", 31.0)[0] == "amber"
    state, wait = signal_state(p, "S1", 40.0)
    assert state == "red" and wait == pytest.approx(20.0)


def test_next_green_respects_queue_lead_and_end_guard():
    p = plan()
    assert next_green_arrival(p, "S1", 10.0) == 10.0            # already green
    assert next_green_arrival(p, "S1", 40.0) == 60.0            # next cycle
    assert next_green_arrival(p, "S1", 40.0, lead_s=4) == 64.0  # after queue
    # 28 s is green, but inside the 3 s end guard -> pushed to next green
    assert next_green_arrival(p, "S1", 28.0, guard_s=3) == 60.0


# ------------------------------- GLOSA --------------------------------- #
def test_advice_never_exceeds_speed_limit():
    p = plan()
    for d in range(30, 1500, 37):
        for now in range(0, 120, 7):
            a = advise(float(d), float(now), p, "S1", LIMIT)
            if a.advised_speed_kmph is not None:
                assert a.advised_speed_kmph <= LIMIT


def test_advised_speed_lands_inside_usable_green():
    p = plan()
    for d in range(60, 900, 23):
        for now in range(0, 60, 5):
            a = advise(float(d), float(now), p, "S1", LIMIT)
            if a.action != "ease_off":
                continue
            t_arrive = now + d / (a.advised_speed_kmph / 3.6)
            state, left = signal_state(p, "S1", t_arrive)
            assert state == "green", (d, now, a)
            assert left >= 3.0 - 1e-6        # never in the end guard


def test_no_amber_chasing():
    # 300 m out at t=0: at the limit you arrive at t=27, inside the last
    # 3 s of green. The advisor must NOT say "hold speed".
    a = advise(300.0, 0.0, plan(), "S1", LIMIT)
    assert a.action in ("ease_off", "prepare_to_stop")
    if a.advised_speed_kmph is not None:
        assert 0 + 300.0 / (a.advised_speed_kmph / 3.6) >= 60.0


def test_red_too_long_says_prepare_to_stop_without_a_speed():
    # 40 m from the line, red for another 25 s: no sane speed makes it.
    a = advise(40.0, 35.0, plan(), "S1", LIMIT)
    assert a.action == "prepare_to_stop" and a.advised_speed_kmph is None


def test_degraded_junction_gets_no_timing_advice():
    a = advise(300.0, 0.0, plan(), "S1", LIMIT,
               mode=DegradedMode.FLASHING_AMBER)
    assert a.action == "no_advice" and a.signal_state == "unknown"
    assert a.advised_speed_kmph is None


# ------------------------------ trip plan ------------------------------ #
ORIGIN = (12.9795, 77.5990)          # just west of J1, a little south
DEST = (12.9805, 77.6145)            # just east of J4


def test_match_finds_corridor_direction_and_signals():
    m = advisor().match(ORIGIN, DEST)
    assert m.direction == 1 and m.signals == ["J1", "J2", "J3", "J4"]
    back = advisor().match(DEST, ORIGIN)
    assert back.direction == -1 and back.signals == ["J4", "J3", "J2", "J1"]


def test_trip_off_corridor_is_declined_not_guessed():
    p = advisor().plan((13.10, 77.40), (13.11, 77.41), 8 * 3600, 9 * 3600)
    assert not p.ok and "km from" in p.reason and "closer to the blue" in p.reason


def test_two_points_at_the_same_spot_along_the_corridor_are_explained():
    # one just north, one just south of the same stretch of road
    p = advisor().plan((12.9815, 77.6050), (12.9785, 77.6052),
                       8 * 3600, 9 * 3600)
    assert not p.ok and "apart along" in p.reason and "further along" in p.reason


def test_best_start_avoids_the_peak():
    p = advisor().plan(ORIGIN, DEST, 7 * 3600, 10 * 3600)
    assert p.ok
    peak = next(o for o in p.options if o.depart == "09:15")
    assert p.best.travel_time_s < peak.travel_time_s
    assert p.best.depart != "09:15"
    assert p.best.load < peak.load


def test_wave_entry_time_is_a_real_green_at_the_first_signal():
    adv = advisor()
    p = adv.plan(ORIGIN, DEST, 7 * 3600, 7.5 * 3600)
    assert p.best.wave and len(p.wave_at_first_signal) == 3
    from sccp.advisor import parse_hhmm
    t = parse_hhmm(p.wave_at_first_signal[0])
    assert signal_state(adv.plans["J1"], "S1", t)[0] == "green"


def test_ledger_spreads_people_instead_of_stacking_one_slot():
    adv = advisor()
    first = adv.plan(ORIGIN, DEST, 7 * 3600, 7.5 * 3600, commit=True).best
    picks = {first.depart}
    for _ in range(400):
        picks.add(adv.plan(ORIGIN, DEST, 7 * 3600, 7.5 * 3600,
                           commit=True).best.depart)
    assert len(picks) > 1, "advisor kept sending everyone to one slot"


def test_lookahead_follows_the_wave_downstream():
    adv = advisor()
    # just past J1, 6 s into its green, at design speed -> hold, hold...
    rows = adv.advise("C1", 1, dist_m=1.0, now_s=6.0)
    assert rows[0].junction_id == "J2"
    assert all(r.action == "hold" for r in rows), [r.action for r in rows]


def test_match_carries_real_road_paths_for_the_map():
    from sccp.demo import build_demo
    _c, _p, _w, adv = build_demo()
    m = adv.match((12.9800, 77.6215), (12.9865, 77.6462))
    assert m is not None
    # the drive map follows road geometry, not a straight line
    assert len(m.access_path) > 2 and len(m.egress_path) > 2
    assert tuple(m.access_path[0]) == (12.98, 77.6215)
    assert tuple(m.access_path[-1]) == tuple(m.entry_point)
    assert tuple(m.egress_path[0]) == tuple(m.exit_point)


# --------------------------------------------------------------------- #
# Green corridor, concept 1: a held green that moves down the corridor   #
# --------------------------------------------------------------------- #
from datetime import time as _time

import pytest

from sccp.demo import build_site
from sccp.engine import hold as hold_eng
from sccp.models import GreenHold, SafetyEnvelope

A_PT, B_PT = (12.9800, 77.6215), (12.9865, 77.6462)


def test_each_signal_opens_later_by_the_travel_time():
    """The user's example: 07:30-07:40 at one signal, and the signal
    before it 07:28-07:38 when it is 2 minutes away."""
    corridor, plans, _w, adv = build_site("BLR-C1")
    h = adv.holds[("BLR-C1", 1)]
    win = hold_eng.junction_windows(corridor, h)
    js = corridor.junctions
    v = h.design_speed_kmph / 3.6
    first = win[js[0].junction_id][0]
    assert first == (7 * 3600 + 30 * 60, 7 * 3600 + 40 * 60)
    for j in js:
        o, e = win[j.junction_id][0]
        assert e - o == pytest.approx(600.0)
        assert o - first[0] == pytest.approx(j.dist_from_start_m / v)


def test_riding_the_window_meets_green_at_every_signal():
    corridor, _p, _w, adv = build_site("BLR-C1")
    h = adv.holds[("BLR-C1", 1)]
    win = hold_eng.junction_windows(corridor, h)
    v = h.design_speed_kmph / 3.6
    for enter in (7 * 3600 + 30 * 60, 7 * 3600 + 35 * 60, 7 * 3600 + 40 * 60 - 1):
        for j in corridor.junctions:
            t = enter + j.dist_from_start_m / v
            assert any(o <= t <= e for o, e in win[j.junction_id]), (enter, j.name)


def test_plan_rides_the_window_and_stops_nowhere():
    _c, _p, _w, adv = build_site("BLR-C1")
    p = adv.plan(A_PT, B_PT, 7 * 3600, 11 * 3600)
    assert p.best.green and p.best.expected_stops == 0
    g = p.green_corridor
    assert g and g.active and len(g.passes) == 7
    # every row of the table: you arrive inside that signal's window
    for r in g.passes:
        assert r["open_s"] <= r["arrive_s"] <= r["close_s"]
    assert g.speed_lo_kmph <= g.design_speed_kmph <= g.speed_hi_kmph
    inside = [o for o in p.options if o.green]
    outside = [o for o in p.options if not o.green]
    assert inside and outside
    assert max(o.travel_time_s for o in inside) < min(o.travel_time_s for o in outside)


def test_a_time_range_with_no_window_says_so_and_lists_the_windows():
    _c, _p, _w, adv = build_site("BLR-C1")
    p = adv.plan(A_PT, B_PT, 7 * 3600, 7 * 3600 + 20 * 60)
    assert p.green_corridor is None and not p.best.green
    assert len(p.windows_today) == 3


def test_the_other_direction_has_its_own_schedule():
    _c, _p, _w, adv = build_site("BLR-C1")
    back = adv.plan(B_PT, A_PT, 17 * 3600, 20 * 3600)
    assert back.best.green and back.match.direction == -1
    # and the morning windows do not apply against the flow
    am = adv.plan(B_PT, A_PT, 7 * 3600, 10 * 3600)
    assert not any(o.green for o in am.options)


def test_speed_advice_follows_the_held_green_not_the_cycle():
    corridor, _p, _w, adv = build_site("BLR-C1")
    # 400 m before signal 2, mid-window, at design speed
    t0 = 7 * 3600 + 31 * 60
    rows = adv.advise("BLR-C1", 1, corridor.junctions[1].dist_from_start_m - 400.0, t0)
    assert rows[0].action == "green_corridor"
    assert rows[0].advised_speed_kmph <= adv.speed_limit_kmph
    # outside any window the ordinary cycle advice is back
    rows = adv.advise("BLR-C1", 1, corridor.junctions[1].dist_from_start_m - 400.0,
                      12 * 3600)
    assert rows[0].action != "green_corridor"


def test_hold_gate_refuses_what_it_should():
    ok = dict(corridor_id="X", opens=[_time(7, 30)])
    with pytest.raises(ValueError):                        # nobody approved it
        GreenHold(**ok).check(SafetyEnvelope())
    with pytest.raises(ValueError):                        # longer than the envelope
        GreenHold(**ok, length_s=1200, approved_by="x").check(SafetyEnvelope())
    GreenHold(**ok, approved_by="x").check(SafetyEnvelope())
    with pytest.raises(ValueError):                        # no recovery for the cross street
        GreenHold(corridor_id="X", approved_by="x",
                  opens=[_time(7, 30), _time(7, 42)])
    with pytest.raises(ValueError):                        # advisor won't take it either
        _c, plans, _w, adv = build_site("BLR-C1")
        from sccp.advisor import TripAdvisor
        TripAdvisor(list(adv.corridors.values()), plans,
                    holds=[GreenHold(corridor_id="BLR-C1", opens=[_time(7, 30)])])


def test_cost_to_the_cross_streets_is_reported():
    corridor, plans, _w, adv = build_site("BLR-C1")
    c = hold_eng.cost(corridor, plans, adv.holds[("BLR-C1", 1)])
    assert c["worst_cross_wait_s"] >= 600
    assert c["worst_cross_queue_veh"] > 50 and c["worst_clear_s"] > 120


def test_three_routes_all_build():
    from sccp.demo import build_sites
    sites = build_sites()
    assert set(sites) == {"BLR-C1", "BLR-C2", "BLR-C3"}
    for sid, (c, _p, _w, a) in sites.items():
        assert len(c.junctions) >= 4 and a.holds
