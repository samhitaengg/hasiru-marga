"""Start a new city pack from an OpenStreetMap road graph and a signals file.

    python tools/new_city.py --id pune --name Pune \
        --graphml pune.graphml --signals pune_signals.geojson \
        --drive-side left --timezone Asia/Kolkata --authority "Pune Municipal Corporation"

Writes cities/<id>/city.json and cities/<id>/data/. Everything it cannot know
(safety limits, traffic counts, people, controller) is written as a clearly
marked placeholder; open /setup to see what is left and fill it in.

Inputs
  --graphml   a road network saved as GraphML, for example with OSMnx
              (ox.save_graphml). The tool uses trunk, primary, secondary and
              tertiary roads.
  --signals   a GeoJSON file of Point features, one per signalised junction.
              From OpenStreetMap this is highway=traffic_signals; from your
              authority it is their inventory (then pass --signals-source authority).

The tool does not download anything. See docs/OPERATOR_GUIDE.md for two ways
to get these files.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from sccp.city import CITIES, CityPack, load_city, save_city  # noqa: E402
import build_network_data  # noqa: E402


def main(argv=None) -> Path:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--id", required=True, help="short lowercase id, e.g. pune")
    ap.add_argument("--name", required=True)
    ap.add_argument("--graphml", required=True)
    ap.add_argument("--signals", required=True)
    ap.add_argument("--country", default="")
    ap.add_argument("--authority", default="")
    ap.add_argument("--timezone", default="UTC")
    ap.add_argument("--drive-side", choices=["left", "right"], required=True)
    ap.add_argument("--signals-source", choices=["osm", "authority"], default="osm")
    ap.add_argument("--out", default=str(CITIES), help="folder holding city packs")
    ns = ap.parse_args(argv)

    root = Path(ns.out) / ns.id
    if (root / "city.json").exists():
        sys.exit(f"{root / 'city.json'} already exists. Pick another id or "
                 "delete the folder first.")
    stats = build_network_data.main(ns.graphml, ns.signals, root / "data")
    pad = 0.01
    pack = {
        "id": ns.id, "name": ns.name, "country": ns.country,
        "authority": ns.authority, "timezone": ns.timezone,
        "drive_side": ns.drive_side,
        "bounds": {"south": round(stats["south"] - pad, 4),
                   "north": round(stats["north"] + pad, 4),
                   "west": round(stats["west"] - pad, 4),
                   "east": round(stats["east"] + pad, 4)},
        "data": {"roads": "data/roads.json.gz", "signals": "data/signals.json",
                 "replays": "replays", "legacy": "legacy",
                 "signals_source": ns.signals_source},
        "notes": "Created by tools/new_city.py. Safety limits and traffic "
                 "counts are shipped defaults until confirmed in /setup.",
    }
    (root / "city.json").write_text(json.dumps(pack, indent=2) + "\n",
                                    encoding="utf-8")
    city = load_city(root)            # validates, fills defaults
    save_city(city)
    print(f"\ncity pack written to {root}")
    print(f"start it:  python run_app.py --city {ns.id}")
    print("then open http://localhost:8100/setup to finish the inputs")
    return root


if __name__ == "__main__":
    main()
