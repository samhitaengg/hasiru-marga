# Dataset licensing and provenance

## OpenStreetMap

© OpenStreetMap contributors. ODbL 1.0 applies to the OSM-derived databases
and their applicable derivatives. See https://www.openstreetmap.org/copyright
and https://opendatacommons.org/licenses/odbl/1-0/ for terms.

- cities/bengaluru/data/roads.json.gz: major-road graph derived from the
  OSMnx drive graph using tools/build_network_data.py.
- cities/bengaluru/data/signals.json: OSM signal nodes enriched with nearby
  road names by tools/build_network_data.py. Names are proximity-based.
- cities/bengaluru/legacy/signals.geojson: Overpass signal node extract.
- cities/bengaluru/legacy/roads_blr_c{1,2,3}.json: corridor subsets generated
  with tools/extract_roads.py from the OSMnx graph.

Extraction manifests and query are in cities/bengaluru/provenance/.
The signal manifest hashes describe the original audit outputs. The road
manifest hashes the source GraphML. These large source files are retained
separately by the maintainer. Regenerate with the documented bounds, query,
OSMnx version and scripts. OSM changes over time, so a new download can differ.

## Demonstration data

City schedules, safety limits and traffic demand in city.json are invented
for research. Simulation outputs in sim/out_hold/ and recorded replays
under cities/bengaluru/replays/ are generated from model inputs and OSM
geometry. Their OSM-derived content remains subject to applicable ODbL
attribution and database obligations. These outputs do not establish
measured traffic benefits or authority approval.

## Refresh procedure

From a source checkout, use `python tools/osm_audit.py signals --out <new-dir>`
and `python tools/osm_audit.py roads --out <new-dir>` in an environment
with OSMnx 2.x for the road command. Review the new manifests and compare
the signal snapshot before rebuilding. See the script help for bounds and
offline import options. Extracts change as OSM is edited.

Use tools/build_network_data.py with the GraphML and signals.geojson to
build a new candidate directory. Use tools/extract_roads.py for each
legacy corridor. Run pytest and the relevant SUMO experiments before
replacing any published results. Archive raw inputs and their hashes.
