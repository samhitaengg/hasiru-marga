"""City packs, the setup checklist, and the Claude configuration panel."""
import json
import shutil

import pytest
from fastapi.testclient import TestClient

from sccp import setup_assist as sa
from sccp.api import app as api
from sccp.audit.log import AuditLog
from sccp.city import CityPack, available, get_city, load_city, set_city


@pytest.fixture()
def pack(tmp_path):
    """A scratch copy of the Bengaluru pack's city.json, so tests never edit it."""
    src = get_city()
    shutil.copy(src.root / "city.json", tmp_path / "city.json")
    shutil.copytree(src.root / "data", tmp_path / "data")
    prev = get_city()
    c = set_city(load_city(tmp_path))
    yield c
    set_city(prev)


def test_bengaluru_pack_loads_and_validates():
    c = load_city("bengaluru")
    assert c.drive_side == "left" and len(c.demo_paths) == 4
    assert c.envelope().max_hold_s == 900
    assert "bengaluru" in available()


def test_bad_packs_are_refused():
    raw = json.loads((get_city().root / "city.json").read_text())
    bad = dict(raw, bounds={"south": 13, "north": 12, "west": 77, "east": 78})
    with pytest.raises(ValueError):
        CityPack.model_validate(bad)
    far = json.loads(json.dumps(raw))
    far["demo_paths"][0]["start"] = {"lat": 40.0, "lon": -3.0}
    with pytest.raises(ValueError, match="outside"):
        CityPack.model_validate(far)
    nosafe = json.loads(json.dumps(raw))
    nosafe["safety"]["min_amber_s"]["value"] = 1       # below the envelope floor
    with pytest.raises(ValueError):
        CityPack.model_validate(nosafe)


def test_checklist_marks_placeholders():
    rows = {r["id"]: r for r in sa.checklist(get_city())}
    assert rows["roads"]["state"] == "ok"
    assert rows["safety"]["state"] == "placeholder"
    assert rows["traffic"]["state"] == "placeholder"
    assert rows["people"]["state"] == "missing"


def test_patch_cannot_touch_people_or_confirm_safety(pack):
    p = {"people": {"approvers": ["Claude"]},
         "safety": {"max_hold_s": {"value": 600, "confirmed": True,
                                   "confirmed_by": "Claude"}},
         "traffic": {"placeholder": False}, "authority": "Pune Municipal Corporation"}
    d = sa.dry_run(pack, p)
    assert any("people" in e for e in d["errors"])
    new = d["_result"]
    assert new.safety["max_hold_s"].value == 600
    assert new.safety["max_hold_s"].confirmed is False
    assert new.traffic.placeholder is True
    assert new.authority == "Pune Municipal Corporation"


def test_patch_that_breaks_the_envelope_is_refused(pack):
    d = sa.dry_run(pack, {"safety": {"max_hold_s": 5000}})
    assert not d["ok"] and d["errors"]
    d = sa.dry_run(pack, {"safety": {"made_up": 3}})
    assert any("unknown" in e for e in d["errors"])


def test_extract_patch_variants():
    assert sa.extract_patch('Sure.\n```json\n{"name": "X"}\n```\nDone') == {"name": "X"}
    assert sa.extract_patch('{"name": "Y"}') == {"name": "Y"}
    assert sa.extract_patch("no json here") is None


def test_ask_with_stub_and_apply_writes_audit(pack):
    sent = {}

    def stub(headers, body):
        sent["key"], sent["model"] = headers["x-api-key"], body["model"]
        return {"content": [{"type": "text", "text":
                "Pune drives on the left.\n```json\n"
                '{"name": "Pune", "authority": "PMC", "timezone": "Asia/Kolkata"}'
                "\n```"}]}
    res = sa.ask(pack, "set this up for Pune", "sk-test", post=stub)
    assert sent["key"] == "sk-test" and res["check"]["ok"]
    log = AuditLog()
    out = sa.apply_patch(pack, res["patch"], "Asha", log)
    assert out["applied"] == 2
    assert load_city(pack.root).name == "Pune"
    ev = [e for e in log.tail(5) if e["event"] == "city.config.changed"]
    assert ev and ev[-1]["actor"] == "Asha" and ev[-1]["source"] == "assistant"
    assert (pack.root / "city.json.bak").exists()
    with pytest.raises(ValueError):
        sa.apply_patch(pack, res["patch"], "", log)


def test_confirm_needs_name_and_source(pack):
    log = AuditLog()
    with pytest.raises(ValueError):
        sa.confirm(pack, "max_hold_s", "", "IRC:93", log)
    with pytest.raises(ValueError):
        sa.confirm(pack, "max_hold_s", "Asha", "x", log)
    sa.confirm(pack, "max_hold_s", "Asha", "BTP circular 12/2026", log)
    s = load_city(pack.root).safety["max_hold_s"]
    assert s.confirmed and s.confirmed_by == "Asha"
    sa.confirm(pack, "traffic", "Asha", "Count survey Oct 2026", log)
    assert load_city(pack.root).traffic.placeholder is False


def test_api_key_error_is_clean():
    with pytest.raises(ValueError, match="No API key"):
        sa.call_claude("", "m", "s", "u")


def test_setup_endpoints(pack):
    c = TestClient(api.app)
    assert c.get("/setup").status_code == 200
    st = c.get("/setup/api/status").json()
    assert st["counts"]["missing"] >= 1
    assert c.get("/ops/config").json()["id"] == pack.id
    pr = c.post("/setup/api/prompt", json={"question": "centre on Pune"}).json()["prompt"]
    assert "city.json" in pr and "centre on Pune" in pr
    r = c.post("/setup/api/reply", json={"reply": 'ok ```json\n{"country":"Bharat"}\n```'})
    assert r.json()["check"]["ok"]
    assert c.post("/setup/api/apply", json={"patch": {"country": "Bharat"},
                                            "actor": ""}).status_code == 422
    ok = c.post("/setup/api/apply", json={"patch": {"country": "Republic of India"}, "actor": "Asha"})
    assert ok.status_code == 200
    assert c.get("/setup/api/status").json()["restart_needed"] is True
    p = c.post("/setup/api/people", json={"authors": ["Ravi", " Ravi "],
                                          "approvers": ["Meena"], "actor": "Asha"})
    assert p.status_code == 200
    assert load_city(pack.root).people.authors == ["Ravi"]
    # no key and no server access -> readable error, not a crash
    e = c.post("/setup/api/ask", json={"question": "hi", "api_key": ""})
    assert e.status_code == 422 and "key" in e.json()["detail"].lower()


def _tiny_graphml(path):
    keys = ["y", "x", "length", "highway", "name", "geometry"]
    out = ['<?xml version="1.0"?><graphml xmlns="http://graphml.graphdrawing.org/xmlns">']
    for i, k in enumerate(keys):
        dom = "node" if k in ("y", "x") else "edge"
        out.append(f'<key id="d{i}" for="{dom}" attr.name="{k}" attr.type="string"/>')
    out.append('<graph edgedefault="directed">')
    pts = {str(i): (18.50 + 0.002 * (i // 3), 73.85 + 0.002 * (i % 3)) for i in range(9)}
    for n, (la, lo) in pts.items():
        out.append(f'<node id="{n}"><data key="d0">{la}</data><data key="d1">{lo}</data></node>')
    for a in range(9):
        for b in (a + 1, a + 3):
            if b < 9 and (b != a + 1 or a % 3 != 2):
                for u, v in ((a, b), (b, a)):
                    out.append(f'<edge source="{u}" target="{v}"><data key="d2">220</data>'
                               f'<data key="d3">primary</data><data key="d4">Road {a}</data></edge>')
    out.append("</graph></graphml>")
    path.write_text("".join(out), encoding="utf-8")


def test_new_city_tool_builds_a_loadable_pack(tmp_path):
    import sys
    sys.path.insert(0, str(__import__("pathlib").Path(__file__).parents[1] / "tools"))
    import new_city
    g, s = tmp_path / "t.graphml", tmp_path / "s.geojson"
    _tiny_graphml(g)
    s.write_text(json.dumps({"type": "FeatureCollection", "features": [
        {"type": "Feature", "geometry": {"type": "Point", "coordinates": [73.852, 18.502]},
         "properties": {"@id": "node/1"}}]}), encoding="utf-8")
    root = new_city.main(["--id", "testville", "--name", "Testville", "--graphml", str(g),
                          "--signals", str(s), "--drive-side", "right",
                          "--out", str(tmp_path / "cities")])
    c = load_city(root)
    assert c.drive_side == "right" and c.bounds.contains(c.center)
    assert (root / "data" / "roads.json.gz").is_file()
    rows = {r["id"]: r for r in sa.checklist(c)}
    assert rows["roads"]["state"] == "ok" and rows["demo"]["state"] == "placeholder"
    prev = get_city()
    try:
        set_city(c)
        from sccp.network.pathbuilder import MajorGraph, SignalIndex
        assert len(MajorGraph.load().nodes) == 9
        assert len(SignalIndex.load().recs) == 1
    finally:
        set_city(prev)
