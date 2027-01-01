"""Operator console: path builder, preview model, approval workflow, API."""
from datetime import time

import pytest
from fastapi.testclient import TestClient

from sccp.advisor import TripAdvisor
from sccp.api import app as api
from sccp.engine.preview import preview
from sccp.models.hold import GreenHold
from sccp.network.pathbuilder import (MajorGraph, SignalIndex,
                                      corridor_from_route, signals_along)
from sccp.ops.build import DEMO_PATHS, build_record
from sccp.ops.store import CorridorStore, Status, StoreError

MAJ = DEMO_PATHS["MAJ-KRP"]


@pytest.fixture(scope="module")
def rec_factory():
    g, idx = MajorGraph.load(), SignalIndex.load()
    return lambda rid="T1", author="Asha": build_record(
        rid, MAJ[0], MAJ[1], MAJ[2], author, g, idx)


def test_route_is_long_and_has_many_signals():
    g, idx = MajorGraph.load(), SignalIndex.load()
    for rid, (name, a, b, _t) in DEMO_PATHS.items():
        r = g.route(a, b)
        sg = signals_along(r, idx)
        assert 8_000 < r.length_m < 20_000, rid
        # Demo route coverage depends on the current OSM snapshot.
        minimum = {"MAJ-KRP": 20, "MAR-MAJ": 20, "HEB-SLK": 20, "JAY-HEB": 15}
        assert len(sg) >= minimum[rid], rid
        assert [s.along_m for s in sg] == sorted(s.along_m for s in sg)


def test_distance_is_along_the_road_not_straight_line():
    g, idx = MajorGraph.load(), SignalIndex.load()
    r = g.route(MAJ[1], MAJ[2])
    c = corridor_from_route("X", "x", r, signals_along(r, idx))
    last = c.junctions[-1]
    straight = ((last.lat - c.junctions[0].lat) ** 2
                + (last.lon - c.junctions[0].lon) ** 2) ** .5 * 111_000
    assert c.junctions[-1].dist_from_start_m > straight * 1.05


def test_locate_follows_the_polyline(rec_factory):
    c = rec_factory().corridor
    i = len(c.path) // 2
    mid = c.path[i]
    along, off, snapped = TripAdvisor.locate(c, mid[0], mid[1])
    assert off < 1.0 and abs(along - c.path_cum_m[i]) < 15.0
    far = TripAdvisor.locate(c, mid[0] + 0.2, mid[1] + 0.2)
    assert far[1] > 5_000                       # reports a big offset, no crash


def test_flags_turns_and_pedestrian_crossings():
    g, idx = MajorGraph.load(), SignalIndex.load()
    r = g.route(DEMO_PATHS["JAY-HEB"][1], DEMO_PATHS["JAY-HEB"][2])
    sg = signals_along(r, idx)
    assert any(s.turn in ("left", "right") for s in sg)
    assert all(s.flags for s in sg if s.crossing)


def test_preview_is_deterministic_and_has_a_trade(rec_factory):
    rec = rec_factory()
    h = GreenHold(corridor_id="T1", direction=1, opens=[time(7, 30)])
    a = preview(rec.corridor, rec.plans, h)
    b = preview(rec.corridor, rec.plans, h)
    assert a == b
    assert a["per_window"]["cross_lost_veh_h"] > 0       # side streets pay
    assert a["probe"]["with_hold_s"] <= a["probe"]["normal_s"]
    assert a["worst_junction"]["clear_s"] > 0
    assert len(a["sensitivity"]) == 4 and "not_modelled" in a["assumptions"]
    assert a["per_day"]["main_saved_veh_h"] == a["per_window"]["main_saved_veh_h"]


def test_more_side_street_demand_costs_more(rec_factory):
    rec = rec_factory()
    h = GreenHold(corridor_id="T1", direction=1, opens=[time(7, 30)])
    lo = preview(rec.corridor, rec.plans, h, cross_vph=200)
    hi = preview(rec.corridor, rec.plans, h, cross_vph=700)
    assert hi["per_window"]["cross_lost_veh_h"] > lo["per_window"]["cross_lost_veh_h"]


# ---------------------------------------------------------------- workflow
def ready(rec_factory, rid="T1", author="Asha"):
    st = CorridorStore()
    st.add(rec_factory(rid, author))
    st.set_schedule(rid, author, 1, [time(7, 30), time(8, 30)])
    return st


def test_cannot_approve_without_preview(rec_factory):
    st = ready(rec_factory)
    with pytest.raises(StoreError, match="preview"):
        st.approve("T1", "Ravi")


def test_author_cannot_approve_own_schedule(rec_factory):
    st = ready(rec_factory)
    st.preview("T1", "Asha")
    with pytest.raises(StoreError, match="maker-checker"):
        st.approve("T1", " asha ")
    st.approve("T1", "Ravi")
    assert st.get("T1").status == Status.APPROVED


def test_editing_after_approval_sends_it_back_to_draft(rec_factory):
    st = ready(rec_factory)
    st.preview("T1", "Asha")
    st.approve("T1", "Ravi")
    st.set_schedule("T1", "Asha", 1, [time(7, 45)])
    r = st.get("T1")
    assert r.status == Status.DRAFT and not r.approver
    with pytest.raises(StoreError):
        st.publish("T1", "Ravi")


def test_safety_gate_refuses_long_and_crowded_windows(rec_factory):
    st = ready(rec_factory)
    with pytest.raises(StoreError, match="envelope"):
        st.set_schedule("T1", "Asha", 1, [time(7, 30)], length_s=1200)
    with pytest.raises(StoreError, match="closer than the hold"):
        st.set_schedule("T1", "Asha", 1, [time(7, 30), time(7, 42)])


def test_publish_runs_hook_and_audits(rec_factory):
    seen = []
    st = CorridorStore(on_publish=seen.append)
    st.add(rec_factory())
    st.set_schedule("T1", "Asha", 1, [time(7, 30)])
    st.preview("T1", "Asha")
    st.approve("T1", "Ravi")
    st.publish("T1", "Ravi")
    assert seen and seen[0].id == "T1"
    ev = [r["event"] for r in st.audit.tail(20)]
    for e in ("corridor.created", "corridor.previewed", "corridor.approved",
              "corridor.published"):
        assert e in ev
    assert st.audit.verify_chain()


def test_on_demand_hold_rules(rec_factory):
    st = ready(rec_factory)
    st.preview("T1", "Asha")
    st.approve("T1", "Ravi")
    st.publish("T1", "Ravi")
    with pytest.raises(StoreError, match="reason"):
        st.start_now("T1", "Ravi", " ", 40_000)
    with pytest.raises(StoreError, match="envelope"):
        st.start_now("T1", "Ravi", "ambulance", 40_000, length_s=1500)
    od = st.start_now("T1", "Ravi", "ambulance", 40_000, length_s=600)
    with pytest.raises(StoreError, match="already running"):
        st.start_now("T1", "Ravi", "VIP", 40_000)
    assert st.active_ondemand(40_100)
    st.cancel_ondemand(od.id, "Ravi")
    assert not st.active_ondemand(40_100)
    # clash with the 07:30 window (27,000 s)
    with pytest.raises(StoreError, match="scheduled window"):
        st.start_now("T1", "Ravi", "VIP", 26_900)
    # it ends by itself
    st.start_now("T1", "Ravi", "ambulance", 40_000)
    assert not st.active_ondemand(40_000 + 60 + 600 + 3_000)


# ---------------------------------------------------------------- API
def test_console_api_flow():
    api.store.records.clear()
    c = TestClient(api.app)
    assert c.get("/console").status_code == 200
    r = c.post("/ops/route", json={"start": {"lat": MAJ[1][0], "lon": MAJ[1][1]},
                                   "end": {"lat": MAJ[2][0], "lon": MAJ[2][1]}})
    assert r.status_code == 200 and r.json()["summary"]["signals"] > 20
    body = {"id": "API1", "name": "Majestic to KR Puram", "author": "Asha",
            "start": {"lat": MAJ[1][0], "lon": MAJ[1][1]},
            "end": {"lat": MAJ[2][0], "lon": MAJ[2][1]}}
    assert c.post("/ops/corridors", json=body).status_code == 200
    assert c.post("/ops/corridors", json=body).status_code == 409   # duplicate
    bad = c.put("/ops/corridors/API1/schedule", json={
        "actor": "Asha", "direction": 1, "opens": ["07:30"], "length_s": 1500})
    assert bad.status_code == 409 and "envelope" in bad.json()["detail"]
    ok = c.put("/ops/corridors/API1/schedule", json={
        "actor": "Asha", "direction": 1, "opens": ["07:30", "08:30"]})
    assert ok.status_code == 200
    assert c.post("/ops/corridors/API1/approve",
                  json={"actor": "Ravi"}).status_code == 409        # no preview
    assert c.post("/ops/corridors/API1/preview",
                  json={"actor": "Asha"}).status_code == 200
    assert c.post("/ops/corridors/API1/approve",
                  json={"actor": "Asha"}).status_code == 409        # maker-checker
    assert c.post("/ops/corridors/API1/approve",
                  json={"actor": "Ravi"}).status_code == 200
    assert c.post("/ops/corridors/API1/publish",
                  json={"actor": "Ravi"}).status_code == 200
    d = c.get("/ops/corridors/API1").json()
    assert d["status"] == "published" and d["junctions"][0]["windows"]
    # the commuter app now serves it, along the real road
    ctx = c.get("/advisor/context?site=API1").json()["corridors"][0]
    assert len(ctx["path"]) > 100 and len(ctx["path_cum"]) == len(ctx["path"])
    dt = ctx["default_trip"]
    plan = c.post("/trips/plan", json={
        "site": "API1", "origin": dt["origin"], "destination": dt["destination"],
        "earliest": "07:00", "latest": "09:00"}).json()
    assert plan["green_corridor"]["active"]
    assert c.post("/ops/corridors/API1/retire",
                  json={"actor": "Ravi"}).status_code == 200
    assert c.get("/advisor/context?site=API1").status_code == 404


def test_compare_page_and_replay():
    import gzip
    import json
    c = TestClient(api.app)
    assert c.get("/compare").status_code == 200
    assert "MAJ-KRP" in c.get("/compare/replays").json()["replays"]
    r = c.get("/compare/replay/MAJ-KRP")
    assert r.status_code == 200
    m = r.json()
    assert m["frames"] == len(m["hold"]["p"]) == len(m["normal"]["p"])
    assert len(m["junctions"]) > 20 and m["hold"]["tracks"]["cr"]
    assert c.get("/compare/replay/NOPE").status_code == 404
    assert c.get("/compare/replay/..%2Fx").status_code in (404, 422)
