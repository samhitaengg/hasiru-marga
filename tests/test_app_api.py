from fastapi.testclient import TestClient

from sccp.api import app as api
from sccp.demo import build_demo
from sccp.hal import MockController
from sccp.models import DegradedMode


def client():
    corridor, plans, _w, advisor = build_demo()
    for j in corridor.junctions:
        if j.junction_id not in api.fleet.junction_ids:
            api.fleet.register(MockController(j.junction_id))
    api.fleet.rollout(list(plans.values()), actor="test")
    api.configure_advisor(advisor)
    return TestClient(api.app), corridor


A, B = [12.9800, 77.6215], [12.9865, 77.6462]


def test_plan_endpoint_steers_around_the_peak():
    c, _ = client()
    r = c.post("/trips/plan", json={"origin": A, "destination": B,
                                    "earliest": "07:00", "latest": "11:00"})
    p = r.json()
    assert r.status_code == 200 and p["ok"]
    worst = max(p["options"], key=lambda o: o["travel_time_s"])
    assert worst["level"] == "jammed"
    assert p["best"]["travel_time_s"] < worst["travel_time_s"] - 120
    assert len(p["match"]["signals"]) == 7


def test_queue_outlasts_the_demand_peak():
    """Demand peaks 09:15; the slowest slot must come AFTER it."""
    c, _ = client()
    p = c.post("/trips/plan", json={"origin": A, "destination": B,
                                    "earliest": "07:00",
                                    "latest": "11:00"}).json()
    worst = max(p["options"], key=lambda o: o["travel_time_s"])
    assert worst["depart"] > "09:15"


def test_advice_goes_quiet_when_a_junction_degrades():
    c, corridor = client()
    nxt = corridor.junctions[1].junction_id
    q = {"corridor_id": corridor.id, "direction": 1, "dist_m": 100, "t": 30000}
    assert c.get("/trips/advice", params=q).json()["rows"][0]["action"] != "no_advice"
    api.fleet.controller(nxt).command_degrade(DegradedMode.FLASHING_AMBER, "test")
    row = c.get("/trips/advice", params=q).json()["rows"][0]
    assert row["action"] == "no_advice" and row["advised_speed_kmph"] is None
    api.fleet.controller(nxt).push_plan(api.advisor.plans[nxt])   # restore


def test_gps_fix_is_located_on_the_corridor():
    c, corridor = client()
    j = corridor.junctions[3]
    r = c.get("/trips/advice", params={"corridor_id": corridor.id,
                                       "direction": 1, "lat": j.lat,
                                       "lon": j.lon, "t": 30000}).json()
    assert abs(r["position_m"] - j.dist_from_start_m) < 5


def test_app_page_is_served():
    c, _ = client()
    assert "When should I leave?" in c.get("/app").text


def test_places_and_locate_endpoints():
    c, corridor = client()
    places = c.get("/advisor/places").json()["places"]
    names = {p["name"] for p in places}
    assert any(p["kind"] == "signal" for p in places)
    assert "Swamy Vivekananda Road" in names
    j = corridor.junctions[2]
    d = c.get("/advisor/locate", params={"lat": j.lat, "lon": j.lon}).json()
    assert d["off_m"] < 5 and d["inside"] and d["reachable"] and d["road"]
    far = c.get("/advisor/locate", params={"lat": 12.9716, "lon": 77.5946}).json()
    assert not far["inside"]


def test_routes_holds_and_site_scoped_planning():
    from sccp.demo import build_sites
    for n, (sid, (c, pl, _w, adv)) in enumerate(build_sites().items()):
        for j in c.junctions:
            if j.junction_id not in api.fleet.junction_ids:
                api.fleet.register(MockController(j.junction_id))
        api.fleet.rollout(list(pl.values()), actor="test")
        api.configure_advisor(adv, default=n == 0)
    cl = TestClient(api.app)
    sites = cl.get("/sites").json()
    assert [s["id"] for s in sites["sites"]] == ["BLR-C1", "BLR-C2", "BLR-C3"]
    assert sites["default"] == "BLR-C1"
    for sid in ("BLR-C2", "BLR-C3"):
        ctx = cl.get(f"/advisor/context?site={sid}").json()["corridors"][0]
        dt = ctx["default_trip"]
        assert ctx["junctions"][0]["holds"]["1"]
        p = cl.post("/trips/plan", json={**dt, "earliest": "07:00",
                                         "latest": "11:00", "site": sid}).json()
        assert p["ok"] and p["best"]["green"] and p["green_corridor"]["active"]
        assert p["match"]["corridor_id"] == sid
    h = cl.get("/holds?site=BLR-C3").json()["holds"]
    assert {x["direction"] for x in h} == {1, -1}
    assert h[0]["approved_by"].startswith("DEMO ONLY")
    assert cl.get("/advisor/context?site=NOPE").status_code == 404
