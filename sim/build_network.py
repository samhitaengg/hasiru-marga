"""Build the SUMO network for a corridor.

Geometry: the corridor is laid out as a straight main road with
junctions at the TRUE along-road distances taken from the Corridor
model (which comes from the real OSM signal inventory). Each junction
gets a perpendicular cross road. Straight geometry is deliberate for
the v1 experiment: coordination benefit depends on distances, speeds
and timings, not on curvature -- and it keeps every result explainable.

Main road: 2 lanes/direction @ 40 km/h. Cross roads: 1 lane/direction
@ 30 km/h. Junction nodes are type="traffic_light" so netconvert
creates TLS we then override at runtime through the HAL.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from sccp.models.corridor import Corridor

MAIN_SPEED = 40 / 3.6    # m/s
CROSS_SPEED = 30 / 3.6
CROSS_STUB = 300.0       # m of cross road each side
APPROACH = 500.0         # m of main road before/after first/last junction


def build(corridor: Corridor, out_dir: str | Path) -> Path:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)

    xs = [j.dist_from_start_m for j in corridor.junctions]
    n = len(xs)

    nodes, edges = [], []
    nodes.append(f'<node id="W" x="{-APPROACH}" y="0" type="priority"/>')
    nodes.append(f'<node id="E" x="{xs[-1] + APPROACH}" y="0" type="priority"/>')
    for i, x in enumerate(xs, start=1):
        nodes.append(f'<node id="J{i}" x="{x}" y="0" type="traffic_light"/>')
        nodes.append(f'<node id="S{i}" x="{x}" y="{-CROSS_STUB}" type="priority"/>')
        nodes.append(f'<node id="N{i}" x="{x}" y="{CROSS_STUB}" type="priority"/>')

    # main road, both directions ("nb" = coordinated direction W->E)
    chain = ["W"] + [f"J{i}" for i in range(1, n + 1)] + ["E"]
    for k, (a, b) in enumerate(zip(chain, chain[1:])):
        edges.append(f'<edge id="main_nb_{k}" from="{a}" to="{b}" '
                     f'numLanes="2" speed="{MAIN_SPEED:.2f}"/>')
        edges.append(f'<edge id="main_sb_{k}" from="{b}" to="{a}" '
                     f'numLanes="2" speed="{MAIN_SPEED:.2f}"/>')
    # cross roads
    for i in range(1, n + 1):
        edges.append(f'<edge id="c{i}_s_in"  from="S{i}" to="J{i}" '
                     f'numLanes="1" speed="{CROSS_SPEED:.2f}"/>')
        edges.append(f'<edge id="c{i}_n_out" from="J{i}" to="N{i}" '
                     f'numLanes="1" speed="{CROSS_SPEED:.2f}"/>')
        edges.append(f'<edge id="c{i}_n_in"  from="N{i}" to="J{i}" '
                     f'numLanes="1" speed="{CROSS_SPEED:.2f}"/>')
        edges.append(f'<edge id="c{i}_s_out" from="J{i}" to="S{i}" '
                     f'numLanes="1" speed="{CROSS_SPEED:.2f}"/>')

    (out / "corridor.nod.xml").write_text(
        "<nodes>\n  " + "\n  ".join(nodes) + "\n</nodes>\n")
    (out / "corridor.edg.xml").write_text(
        "<edges>\n  " + "\n  ".join(edges) + "\n</edges>\n")

    net = out / "corridor.net.xml"
    subprocess.run(
        ["netconvert",
         "--node-files", str(out / "corridor.nod.xml"),
         "--edge-files", str(out / "corridor.edg.xml"),
         "--no-turnarounds",
         "--tls.yellow.time", "3",
         "-o", str(net)],
        check=True, capture_output=True)
    return net
