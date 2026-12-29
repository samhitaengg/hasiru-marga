from datetime import time

import pytest

from sccp.audit.log import AuditLog
from sccp.engine import (StageDemand, adapt_window, coordinate, size_window,
                         webster_plan)
from sccp.hal import Fleet, MockController, PlanRejected
from sccp.models import (ConflictMatrix, Corridor, CorridorJunction,
                         DegradedMode, GreenWindow, Movement, SafetyEnvelope,
                         Stage, TimingPlan)


def movements():
    return [Movement(id="NB_TH", approach_bearing_deg=180, lanes=2),
            Movement(id="SB_TH", approach_bearing_deg=0, lanes=2),
            Movement(id="EB_TH", approach_bearing_deg=270),
            Movement(id="WB_TH", approach_bearing_deg=90)]


def demands(q_main=900.0, q_cross=400.0):
    return [StageDemand("S1", ["NB_TH", "SB_TH"], q_main, 3600.0),
            StageDemand("S2", ["EB_TH", "WB_TH"], q_cross, 1800.0)]


# ------------------------------ Webster ------------------------------- #
def test_webster_produces_valid_plan_and_sensible_split():
    p = webster_plan("J1", movements(), demands(),
                     conflicts=ConflictMatrix.standard_crossroads())
    g = {s.id: s.green_s for s in p.stages}
    assert g["S1"] > g["S2"]            # heavier ratio gets more green
    assert 30 <= p.cycle_s <= 180
    assert p.checksum()


def test_webster_oversaturated_pins_max_cycle():
    p = webster_plan("J1", movements(),
                     demands(q_main=3500.0, q_cross=1700.0))
    assert p.name == "WEBSTER-OVERSAT"
    assert p.cycle_s <= SafetyEnvelope().max_cycle_s + 15  # rounding slack


# ----------------------------- Green wave ----------------------------- #
def corridor3():
    return Corridor(id="C1", name="test corridor", lanes=2, junctions=[
        CorridorJunction(junction_id="J1", lat=12.98, lon=77.58,
                         dist_from_start_m=0, coordinated_stage_id="S1"),
        CorridorJunction(junction_id="J2", lat=12.97, lon=77.585,
                         dist_from_start_m=600, coordinated_stage_id="S1"),
        CorridorJunction(junction_id="J3", lat=12.96, lon=77.59,
                         dist_from_start_m=1500, coordinated_stage_id="S1"),
    ])


def plans_same_cycle():
    out = {}
    for jid in ("J1", "J2", "J3"):
        out[jid] = TimingPlan(
            junction_id=jid, movements=movements(),
            stages=[Stage(id="S1", movement_ids=["NB_TH", "SB_TH"], green_s=30),
                    Stage(id="S2", movement_ids=["EB_TH", "WB_TH"], green_s=22)],
            cycle_s=60.0)
    return out


def test_greenwave_vehicle_at_design_speed_meets_green_everywhere():
    corridor, plans = corridor3(), plans_same_cycle()
    res = coordinate(corridor, plans, design_speed_kmph=45.0)
    v = 45.0 / 3.6
    for j in corridor.junctions:
        arrival = j.dist_from_start_m / v
        assert plans[j.junction_id].green_at(arrival, "S1"), \
            f"vehicle hits red at {j.junction_id}"
    assert res.bandwidth_s == 30.0  # tightest coordinated green


def test_greenwave_requires_common_cycle():
    corridor, plans = corridor3(), plans_same_cycle()
    plans["J2"] = TimingPlan(
        junction_id="J2", movements=movements(),
        stages=[Stage(id="S1", movement_ids=["NB_TH", "SB_TH"], green_s=40),
                Stage(id="S2", movement_ids=["EB_TH", "WB_TH"], green_s=32)],
        cycle_s=80.0)
    with pytest.raises(ValueError, match="one cycle length"):
        coordinate(corridor, plans, 45.0)


# ------------------------- Capacity windows --------------------------- #
def test_window_capacity_math():
    c = corridor3()  # 2 lanes, 1650 pcu/hr/lane
    w = GreenWindow(corridor_id="C1", start=time(7, 30), end=time(8, 0),
                    design_speed_kmph=45, cycle_s=60)
    size_window(c, w, coordinated_green_s=30)  # g/C = 0.5
    assert w.theoretical_capacity_pcu == 825   # 1650*2*0.5*0.5h
    assert w.advertised_capacity_pcu == pytest.approx(701, abs=1)


def test_window_shrinks_when_saturated_and_extends_when_empty():
    c = corridor3()
    w = size_window(c, GreenWindow(corridor_id="C1", start=time(7, 30),
                                   end=time(8, 0), design_speed_kmph=45,
                                   cycle_s=60), 30)
    nxt = adapt_window(w, observed_inflow_pcu=700)   # ~100% utilization
    assert nxt.end == time(7, 55)
    nxt2 = adapt_window(w, observed_inflow_pcu=100)  # ~14%
    assert nxt2.end == time(8, 5)


# ------------------------------ HAL/fleet ----------------------------- #
def test_fleet_rollout_ack_reject_and_audit_chain(tmp_path):
    audit = AuditLog(tmp_path / "audit.jsonl")
    fleet = Fleet(audit=audit)
    fleet.register(MockController("J1"))
    # J2's field device is stricter than the control plane: its minimum
    # green (25 s) exceeds the plan's S2 green (22 s) -> must reject.
    fleet.register(MockController(
        "J2", field_envelope=SafetyEnvelope(min_green_s=25)))

    plans = plans_same_cycle()
    results = fleet.rollout([plans["J1"], plans["J2"]])
    by = {r.junction_id: r for r in results}
    assert by["J1"].ok
    assert not by["J2"].ok and "field kernel" in by["J2"].error
    assert audit.verify_chain()
    events = [r["event"] for r in audit.tail(20)]
    assert "plan.push.acked" in events and "plan.push.rejected" in events


def test_fleet_refuses_controller_without_safety_kernel():
    class NakedController(MockController):
        @property
        def supports_safety_kernel(self):
            return False

    with pytest.raises(ValueError, match="registration refused"):
        Fleet().register(NakedController("J9"))


def test_degrade_ladder_semantics():
    c = MockController("J1")
    c.push_plan(plans_same_cycle()["J1"])
    assert c.get_status().mode == DegradedMode.CENTRAL_PLAN
    c.command_degrade(DegradedMode.FLASHING_AMBER, "maintenance")
    with pytest.raises(PlanRejected):
        c.command_degrade(DegradedMode.CENTRAL_PLAN, "oops, going up")
    assert c.request_restore("maintenance complete")
    assert c.get_status().mode == DegradedMode.LOCAL_FIXED_TIME
