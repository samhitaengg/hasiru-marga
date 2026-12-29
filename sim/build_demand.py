"""Demand: heterogeneous Bengaluru-style traffic.

Vehicle mix loosely reflecting Bengaluru registration/flow shares:
two-wheelers dominate, plus cars, autos, buses. Speed factors are
distributions, so not everyone travels at the design speed -- the green
wave must earn its benefit against realistic spread.

Flows (defaults):
  main coordinated direction (nb): 700 veh/h for the first hour
  main opposing (sb):              300 veh/h
  each cross road, each direction: 120 veh/h
"""
from __future__ import annotations

from pathlib import Path

VTYPES = """
  <vType id="tw"   vClass="motorcycle" length="2.0" maxSpeed="16.7"
         accel="3.0" decel="4.5" sigma="0.7" speedFactor="normc(1.0,0.15,0.6,1.4)"/>
  <vType id="car"  vClass="passenger"  length="4.5" maxSpeed="16.7"
         accel="2.4" decel="4.5" sigma="0.5" speedFactor="normc(1.0,0.10,0.7,1.3)"/>
  <vType id="auto" vClass="passenger"  length="3.0" maxSpeed="11.1"
         accel="1.8" decel="4.0" sigma="0.6" speedFactor="normc(0.9,0.10,0.6,1.1)"/>
  <vType id="probe" vClass="passenger" length="4.5" maxSpeed="16.7"
         accel="2.4" decel="4.5" sigma="0.3" speedFactor="1.0" color="0,200,255"/>
  <vType id="bus"  vClass="bus"        length="12.0" maxSpeed="13.9"
         accel="1.2" decel="3.5" sigma="0.4" speedFactor="normc(0.95,0.05,0.8,1.1)"/>
"""

# share of each type in every flow (two-wheeler-heavy mix)
MIX = [("tw", 0.55), ("car", 0.28), ("auto", 0.12), ("bus", 0.05)]


def build(n_junctions: int, out_dir: str | Path,
          main_nb_vph: float = 700, main_sb_vph: float = 300,
          cross_vph: float = 120, demand_end_s: int = 3600,
          main_nb_profile: list[float] | None = None,
          bin_s: int = 900, name: str = "corridor.rou.xml") -> Path:
    """`main_nb_profile`: optional time-varying flow for the coordinated
    direction, one veh/h value per `bin_s` seconds (overrides
    main_nb_vph and demand_end_s for that direction)."""
    out = Path(out_dir)
    nb_edges = " ".join(f"main_nb_{k}" for k in range(n_junctions + 1))
    sb_edges = " ".join(f"main_sb_{k}" for k in reversed(range(n_junctions + 1)))

    routes = [f'<route id="r_nb" edges="{nb_edges}"/>',
              f'<route id="r_sb" edges="{sb_edges}"/>']
    for i in range(1, n_junctions + 1):
        routes.append(f'<route id="r_c{i}_up" edges="c{i}_s_in c{i}_n_out"/>')
        routes.append(f'<route id="r_c{i}_dn" edges="c{i}_n_in c{i}_s_out"/>')

    flows = []
    def add_flows(route: str, vph: float, tag: str,
                  begin: int = 0, end: int | None = None):
        end = demand_end_s if end is None else end
        for vt, share in MIX:
            flows.append(
                f'<flow id="{tag}_{vt}" route="{route}" type="{vt}" '
                f'begin="{begin}" end="{end}" vehsPerHour="{vph * share:.1f}" '
                f'departLane="best" departSpeed="max"/>')

    if main_nb_profile:
        demand_end_s = bin_s * len(main_nb_profile)
        for k, vph in enumerate(main_nb_profile):
            add_flows("r_nb", vph, f"main_nb_b{k}", k * bin_s, (k + 1) * bin_s)
    else:
        add_flows("r_nb", main_nb_vph, "main_nb")
    add_flows("r_sb", main_sb_vph, "main_sb")
    for i in range(1, n_junctions + 1):
        add_flows(f"r_c{i}_up", cross_vph, f"cross{i}_up")
        add_flows(f"r_c{i}_dn", cross_vph, f"cross{i}_dn")

    flows.sort(key=lambda f: int(f.split('begin="')[1].split('"')[0]))
    path = out / name
    path.write_text("<routes>" + VTYPES + "\n  "
                    + "\n  ".join(routes + flows) + "\n</routes>\n")
    return path
