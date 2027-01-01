import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from tools import osm_audit as audit


class AuditTests(unittest.TestCase):
    def test_nodes_and_distance(self):
        doc = {"elements": [{"type": "node", "id": 12, "lat": 12.9, "lon": 77.5,
                             "tags": {"highway": "traffic_signals", "name": "Test"}}]}
        nodes = audit.read_nodes(doc, audit.BBOX)
        self.assertEqual(nodes["12"]["geometry"]["coordinates"], [77.5, 12.9])
        self.assertAlmostEqual(audit.distance((12.9, 77.5), (12.9, 77.5)), 0)

    def test_invalid_response(self):
        for doc in ({"remark": "timeout", "elements": []}, {"elements": []}):
            with self.assertRaises(ValueError):
                audit.read_nodes(doc, audit.BBOX)

    def test_offline_comparison(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            raw = root / "raw.json"
            raw.write_text(json.dumps({"elements": [{"type": "node", "id": 12, "lat": 12.9,
                "lon": 77.5, "tags": {"highway": "traffic_signals"}}]}))
            old = root / "old.json"
            old.write_text(json.dumps([{"id": "node/12", "lat": 12.9, "lon": 77.5},
                                       {"id": "node/13", "lat": 12.9, "lon": 77.5}]))
            out = root / "out"
            command = [sys.executable, str(Path(audit.__file__)), "signals", "--input", str(raw),
                       "--existing", str(old), "--out", str(out)]
            subprocess.run(command, check=True, capture_output=True)
            manifest = json.loads((out / "manifest.json").read_text())
            self.assertEqual(manifest["mode"], "offline_import_unverified")
            self.assertEqual(manifest["comparison"]["old_only"], 1)
            self.assertEqual(manifest["comparison"]["matched_within_tolerance"], 1)
            self.assertNotEqual(subprocess.run(command, capture_output=True).returncode, 0)

    def test_duplicate_rejected(self):
        with self.assertRaises(ValueError):
            audit.existing_nodes([{"id": "node/1", "lat": 1, "lon": 1}] * 2)


if __name__ == "__main__":
    unittest.main()
