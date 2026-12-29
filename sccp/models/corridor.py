"""Corridor and published green-window models.

A Corridor is an ordered chain of junctions with inter-junction
distances. A GreenWindow is the *publishable* artifact: "this corridor
is coordinated for travel at `design_speed_kmph` between `start` and
`end`; residual capacity ~N PCU". The capacity fields exist precisely
because publishing a window induces demand -- we never advertise more
than the corridor can absorb (see engine/capacity.py).
"""
from __future__ import annotations

from datetime import time
from typing import Optional

from pydantic import BaseModel, Field


class CorridorJunction(BaseModel):
    junction_id: str
    name: str = ""
    lat: float
    lon: float
    dist_from_start_m: float = Field(..., ge=0)
    coordinated_stage_id: str = Field(
        ..., description="The stage at this junction that serves the "
                         "corridor's coordinated direction.")


class Corridor(BaseModel):
    id: str
    name: str = ""
    junctions: list[CorridorJunction] = Field(..., min_length=2)
    lanes: int = Field(2, ge=1, description="Effective through lanes in the "
                                            "coordinated direction.")
    saturation_flow_pcu_hr_lane: float = 1650.0  # calibrated for mixed traffic
    # Real road geometry of the corridor (lat, lon) and the along-road
    # distance at each vertex. Empty for the older short demo corridors,
    # which are treated as straight lines between their signals.
    path: list[tuple[float, float]] = Field(default_factory=list)
    path_cum_m: list[float] = Field(default_factory=list)

    @property
    def length_m(self) -> float:
        return self.junctions[-1].dist_from_start_m


class GreenWindow(BaseModel):
    """A published, capacity-bounded coordination window."""
    corridor_id: str
    start: time
    end: time
    design_speed_kmph: float = Field(..., gt=0, le=80)
    cycle_s: float
    direction: int = Field(1, description="+1: wave runs with increasing "
                           "dist_from_start (first junction -> last); "
                           "-1: the opposite way.")
    # capacity accounting -- filled by engine/capacity.py
    theoretical_capacity_pcu: Optional[float] = None
    advertised_capacity_pcu: Optional[float] = None
    utilization_last_run: Optional[float] = Field(
        None, description="Observed inflow / advertised capacity from the "
                          "previous occurrence; drives window adaptation.")
    notes: str = ""
