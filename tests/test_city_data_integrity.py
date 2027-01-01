"""Structural checks for the bundled Bengaluru snapshot."""
import gzip
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "cities" / "bengaluru"


def test_major_graph_structure():
    with gzip.open(ROOT / "data/roads.json.gz", "rt", encoding="utf-8") as f:
        graph = json.load(f)
    nodes, edges, names = graph["nodes"], graph["edges"], graph["names"]
    assert nodes and edges and names
    assert all(-90 <= lat <= 90 and -180 <= lon <= 180 for lat, lon in nodes)
    for u, v, length, cls, name, geometry in edges:
        assert 0 <= u < len(nodes) and 0 <= v < len(nodes)
        assert length > 0
        assert 0 <= cls < 4 and 0 <= name < len(names)
        if geometry:
            assert len(geometry) >= 2
            assert all(-90 <= lat <= 90 and -180 <= lon <= 180 for lat, lon in geometry)


def test_signal_snapshot_matches_geojson():
    signals = json.loads((ROOT / "data/signals.json").read_text(encoding="utf-8"))
    geo = json.loads((ROOT / "legacy/signals.geojson").read_text(encoding="utf-8"))
    features = {f["id"]: f for f in geo["features"]}
    assert len(signals) == len(features) == len({s["id"] for s in signals})
    assert {s["id"] for s in signals} == set(features)
    for s in signals:
        f = features[s["id"]]
        lon, lat = f["geometry"]["coordinates"][:2]
        assert (s["lat"], s["lon"]) == (round(lat, 6), round(lon, 6))
        assert s["name"] == f["properties"].get("name", "")
