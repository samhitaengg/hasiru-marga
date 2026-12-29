"""Trip advisor: origin + destination -> best start time.

Two time scales, deliberately separated:

  MINUTES -- which departure slot. Driven by demand (how loaded the
             corridor is at that time) and by whether a published green
             window runs in the traveler's direction. This is where
             door-to-door time is actually won or lost.
  SECONDS -- when to cross the first signal so the wave carries you.
             With fixed-time plans the wave recurs every cycle, so this
             mostly converts waiting-at-red into leaving-a-bit-later:
             fewer stops, not an earlier arrival. In practice the phone
             handles it en route with speed advice (see glosa.py).

Delay model (transparent on purpose; every term is checkable):
    q  = demand + trips this advisor already sent into the slot
    c* = bottleneck capacity = min over signals of sat * lanes * g/C
  Queue with memory. A residual queue is carried minute by minute
  through the day:  Q <- max(0, Q + (q - c*) dt).  A traveler meeting
  it waits Q/c*. Without this term the model recommends the slot right
  after the peak, when demand has dropped but the queue has not -- the
  twin caught exactly that mistake in an earlier version.
  Per signal:  PF * d1 + d2, with
    d1 = 0.5 C (1 - g/C)^2 / (1 - X g/C)             uniform delay
    d2 = 900 T [(X-1) + sqrt((X-1)^2 + 8 k I X / (c T))], X <= 1
                                                     random overflow
  where X uses the flow the bottleneck lets through, and I < 1
  downstream of the first signal (arrivals there are metered).
PF (progression factor) < 1 only for the coordinated direction while a
green window is active. PF and cruise_factor were calibrated on the
SUMO twin, not on the street -- recalibrate against field travel times.

The SlotLedger is the induced-demand guard: every trip the advisor
sends into a slot is added to that slot's demand, so the app cannot
recommend the same "best" slot to everyone.
"""
from __future__ import annotations

import math
from collections import defaultdict
from typing import Callable, Optional

from pydantic import BaseModel, Field

from ..engine import hold as hold_eng
from ..models.corridor import Corridor, GreenWindow
from ..models.hold import GreenHold
from ..models.plan import TimingPlan
from ..models.safety import DegradedMode
from ..network.loader import haversine_m
from ..network.roads import RoadSubset
from .glosa import SpeedAdvice, advise as glosa_advise
from .signals import next_green_arrival, stage_green

KMPH = 1 / 3.6
SLOT_MIN = 5


def hhmm(t_s: float, seconds: bool = False) -> str:
    t = int(round(t_s)) % 86400
    h, m, s = t // 3600, (t % 3600) // 60, t % 60
    return f"{h:02d}:{m:02d}:{s:02d}" if seconds else f"{h:02d}:{m:02d}"


def parse_hhmm(s: str) -> float:
    parts = [int(p) for p in s.split(":")]
    while len(parts) < 3:
        parts.append(0)
    return parts[0] * 3600 + parts[1] * 60 + parts[2]


# ---------------------------------------------------------------------- #
# Inputs                                                                  #
# ---------------------------------------------------------------------- #
class DemandProfile(BaseModel):
    """Flow into the corridor by time of day, one direction."""
    corridor_id: str
    direction: int
    bin_minutes: int = 15
    flows_vph: list[float]
    source: str = "placeholder"

    def at(self, t_s: float) -> float:
        i = int((t_s % 86400) // (self.bin_minutes * 60))
        return self.flows_vph[min(i, len(self.flows_vph) - 1)]

    @classmethod
    def typical_arterial(cls, corridor_id: str, direction: int,
                         offpeak_vph: float = 500.0,
                         am_peak_vph: float = 1700.0,
                         pm_peak_vph: float = 1300.0) -> "DemandProfile":
        """PLACEHOLDER double-peak shape (09:15 and 18:30). Replace with
        counted or probe-derived flows before trusting any minute."""
        flows = []
        for i in range(96):
            h = i / 4
            am = (am_peak_vph - offpeak_vph) * math.exp(-((h - 9.25) / 1.0) ** 2)
            pm = (pm_peak_vph - offpeak_vph) * math.exp(-((h - 18.5) / 1.3) ** 2)
            night = 0.25 if (h < 5.5 or h > 23) else 1.0
            flows.append(round((offpeak_vph + am + pm) * night, 0))
        return cls(corridor_id=corridor_id, direction=direction,
                   flows_vph=flows, source="placeholder: synthetic double peak")


class SlotLedger:
    """Trips the advisor has already sent into each 5-minute slot."""

    def __init__(self) -> None:
        self._n: dict[tuple[str, int, int], int] = defaultdict(int)
        self.version = 0

    @staticmethod
    def slot(t_s: float) -> int:
        return int((t_s % 86400) // (SLOT_MIN * 60))

    def add(self, corridor_id: str, direction: int, t_s: float,
            n: int = 1) -> None:
        self._n[(corridor_id, direction, self.slot(t_s))] += n
        self.version += 1

    def extra_vph(self, corridor_id: str, direction: int, t_s: float) -> float:
        n = self._n.get((corridor_id, direction, self.slot(t_s)), 0)
        return n * 60.0 / SLOT_MIN


# ---------------------------------------------------------------------- #
# Outputs                                                                 #
# ---------------------------------------------------------------------- #
class TripMatch(BaseModel):
    corridor_id: str
    corridor_name: str
    direction: int
    entry_dist_m: float
    exit_dist_m: float
    entry_point: tuple[float, float]
    exit_point: tuple[float, float]
    access_m: float
    egress_m: float
    signals: list[str]            # junction ids in travel order
    access_path: list[list[float]] = Field(default_factory=list)  # A -> corridor, lat/lon
    egress_path: list[list[float]] = Field(default_factory=list)  # corridor -> B


class SlotOption(BaseModel):
    depart: str                   # HH:MM
    depart_s: float
    arrive: str
    travel_time_s: float
    signal_delay_s: float
    expected_stops: float
    load: float                   # demand / bottleneck capacity
    queue_delay_s: float = 0.0    # wait behind the residual queue
    wave: bool                    # green window in your direction
    level: str                    # free | busy | jammed
    green: bool = False           # inside a green-corridor HOLD window


class GreenCorridorInfo(BaseModel):
    """Concept 1, as it applies to this trip: the held-green window."""
    active: bool                  # the recommended slot rides a hold
    enter_from: str               # window at the point you join the corridor
    enter_to: str
    leave_from: str               # the same window, as a departure time
    leave_to: str
    window_s: float
    design_speed_kmph: float
    speed_lo_kmph: float = 0.0    # speeds that still meet green everywhere
    speed_hi_kmph: float = 0.0
    entry_signal: str = ""
    passes: list[dict] = Field(default_factory=list)   # one row per signal
    approved_by: str = ""
    cross_cost: str = ""


class TripPlan(BaseModel):
    ok: bool
    reason: str = ""
    match: Optional[TripMatch] = None
    options: list[SlotOption] = Field(default_factory=list)
    best: Optional[SlotOption] = None
    leave_at: str = ""            # refined to the wave, HH:MM:SS
    wave_at_first_signal: list[str] = Field(default_factory=list)
    first_signal: str = ""
    free_flow_s: float = 0.0
    notes: list[str] = Field(default_factory=list)
    green_corridor: Optional[GreenCorridorInfo] = None
    windows_today: list[dict] = Field(default_factory=list)


# ---------------------------------------------------------------------- #
_ROUTES: dict[int, object] = {}


def _route_of(corridor: Corridor):
    from ..network.pathbuilder import RoutePath
    key = id(corridor)
    r = _ROUTES.get(key)
    if r is None or r[0] is not corridor:
        rp = RoutePath([tuple(p) for p in corridor.path],
                       list(corridor.path_cum_m),
                       [""] * (len(corridor.path) - 1))
        _ROUTES[key] = r = (corridor, rp)
    return r[1]


class TripAdvisor:
    def __init__(self, corridors: list[Corridor],
                 plans: dict[str, TimingPlan],
                 windows: Optional[list[GreenWindow]] = None,
                 demand: Optional[list[DemandProfile]] = None,
                 roads: Optional[RoadSubset] = None,
                 speed_limit_kmph: float = 40.0,
                 access_speed_kmph: float = 18.0,
                 progression_factor: float = 0.45,
                 cruise_factor: float = 0.88,
                 max_access_m: float = 2500.0,
                 mode_of: Optional[Callable[[str], DegradedMode]] = None,
                 holds: Optional[list[GreenHold]] = None):
        self.corridors = {c.id: c for c in corridors}
        self.holds: dict[tuple[str, int], GreenHold] = {}
        self._hold_win: dict[tuple[str, int], dict] = {}
        for h in holds or []:
            if not h.approved:
                raise ValueError("refusing an unapproved green-corridor hold")
            self.holds[(h.corridor_id, h.direction)] = h
            self._hold_win[(h.corridor_id, h.direction)] = \
                hold_eng.junction_windows(self.corridors[h.corridor_id], h)
        self.plans = plans
        self.windows = windows or []
        self.demand = {(d.corridor_id, d.direction): d for d in demand or []}
        self.roads = roads
        self.speed_limit_kmph = speed_limit_kmph
        self.access_speed_kmph = access_speed_kmph
        self.pf = progression_factor
        # mean achieved cruise speed / limit (mixed traffic never holds
        # the limit: autos, buses, friction)
        self.cruise_factor = cruise_factor
        self._queue_cache: dict[tuple[str, int], tuple[int, list[float], float]] = {}
        self.max_access_m = max_access_m
        self.mode_of = mode_of or (lambda _jid: DegradedMode.CENTRAL_PLAN)
        self.ledger = SlotLedger()

    # ------------------------------------------------------------------ #
    # Geometry                                                            #
    # ------------------------------------------------------------------ #
    @staticmethod
    def locate(corridor: Corridor, lat: float,
               lon: float) -> tuple[float, float, tuple[float, float]]:
        """Project a point onto the corridor.
        Returns (distance along from start, lateral offset, snapped point)."""
        if corridor.path:                       # real road geometry
            along, off, snapped = _route_of(corridor).nearest(lat, lon)
            return along, off, snapped
        kx = 111_320.0 * math.cos(math.radians(lat))
        ky = 111_320.0
        best = (float("inf"), 0.0, (lat, lon))
        js = corridor.junctions
        for a, b in zip(js, js[1:]):
            ax, ay = (a.lon - lon) * kx, (a.lat - lat) * ky
            bx, by = (b.lon - lon) * kx, (b.lat - lat) * ky
            dx, dy = bx - ax, by - ay
            seg2 = dx * dx + dy * dy
            f = 0.0 if seg2 == 0 else max(0.0, min(1.0, -(ax * dx + ay * dy) / seg2))
            px, py = ax + f * dx, ay + f * dy
            off = math.hypot(px, py)
            if off < best[0]:
                along = (a.dist_from_start_m
                         + f * (b.dist_from_start_m - a.dist_from_start_m))
                snapped = (a.lat + f * (b.lat - a.lat),
                           a.lon + f * (b.lon - a.lon))
                best = (off, along, snapped)
        return best[1], best[0], best[2]

    def _path(self, a: tuple[float, float],
              b: tuple[float, float]) -> list[list[float]]:
        if self.roads is not None:
            return self.roads.path(a, b)
        return [[a[0], a[1]], [b[0], b[1]]]

    def _leg_m(self, a: tuple[float, float], b: tuple[float, float]) -> float:
        if self.roads is not None:
            d = self.roads.distance_m(a, b)
            if d is not None:
                return d
        return haversine_m(*a, *b) * 1.3

    def match(self, origin: tuple[float, float],
              destination: tuple[float, float]) -> Optional[TripMatch]:
        best: Optional[TripMatch] = None
        for c in self.corridors.values():
            d_o, off_o, p_o = self.locate(c, *origin)
            d_d, off_d, p_d = self.locate(c, *destination)
            if abs(d_d - d_o) < 200.0:
                continue                      # trip does not use the corridor
            if max(off_o, off_d) > self.max_access_m:
                continue
            direction = 1 if d_d > d_o else -1
            lo, hi = sorted((d_o, d_d))
            sig = [j.junction_id for j in c.junctions
                   if lo - 1.0 <= j.dist_from_start_m <= hi + 1.0]
            if direction < 0:
                sig.reverse()
            if not sig:
                continue
            m = TripMatch(corridor_id=c.id, corridor_name=c.name,
                          direction=direction, entry_dist_m=round(d_o, 1),
                          exit_dist_m=round(d_d, 1), entry_point=p_o,
                          exit_point=p_d,
                          access_m=round(self._leg_m(origin, p_o), 0),
                          egress_m=round(self._leg_m(p_d, destination), 0),
                          signals=sig,
                          access_path=self._path(origin, p_o),
                          egress_path=self._path(p_d, destination))
            if best is None or (m.access_m + m.egress_m
                                < best.access_m + best.egress_m):
                best = m
        return best

    def _why_no_match(self, origin: tuple[float, float],
                      destination: tuple[float, float]) -> str:
        """Say exactly why a trip cannot be planned, so the traveler
        knows which point to move."""
        best = None
        for c in self.corridors.values():
            d_o, off_o, _ = self.locate(c, *origin)
            d_d, off_d, _ = self.locate(c, *destination)
            if best is None or off_o + off_d < best[1]:
                best = (c, off_o + off_d, d_o, off_o, d_d, off_d)
        if best is None:
            return ("No signal corridor is set up yet, so there is no "
                    "signal-timing knowledge to plan with.")
        c, _, d_o, off_o, d_d, off_d = best
        limit = self.max_access_m / 1000
        if max(off_o, off_d) > self.max_access_m:
            which, off = (("start", off_o) if off_o >= off_d
                          else ("destination", off_d))
            return (f"The {which} is {off / 1000:.1f} km from {c.name}. "
                    f"This demo plans trips within {limit:.1f} km of the "
                    f"blue corridor, because that is where signal timing "
                    f"is known. Move the {which} closer to the blue road.")
        if abs(d_d - d_o) < 200.0:
            return (f"Start and destination are only {abs(d_d - d_o):.0f} m "
                    f"apart along {c.name}. The advisor plans trips that "
                    f"travel along the blue road for at least 200 m. Move "
                    f"one point further along it.")
        return (f"No managed signal lies between the start and the "
                f"destination on {c.name}, so there is no signal timing "
                f"to plan with.")

    def describe(self, lat: float, lon: float) -> dict:
        """What is at this point: nearest road name, and how it sits
        relative to the closest corridor."""
        best = None
        for c in self.corridors.values():
            along, off, _ = self.locate(c, lat, lon)
            if best is None or off < best["off_m"]:
                best = {"corridor_id": c.id, "corridor": c.name,
                        "along_m": round(along), "off_m": round(off)}
        inside = self.roads.contains(lat, lon) if self.roads else True
        return {"road": self.roads.nearest_name(lat, lon) if self.roads else "",
                "inside": inside, "reachable":
                    best is not None and best["off_m"] <= self.max_access_m,
                **(best or {})}

    # ------------------------------------------------------------------ #
    # Delay model                                                         #
    # ------------------------------------------------------------------ #
    def _window(self, corridor_id: str, direction: int,
                t_s: float) -> Optional[GreenWindow]:
        for w in self.windows:
            if w.corridor_id != corridor_id or w.direction != direction:
                continue
            s = w.start.hour * 3600 + w.start.minute * 60
            e = w.end.hour * 3600 + w.end.minute * 60
            if s <= (t_s % 86400) < e:
                return w
        return None

    def _stage(self, corridor: Corridor, jid: str) -> str:
        return next(j.coordinated_stage_id for j in corridor.junctions
                    if j.junction_id == jid)

    def _capacity(self, corridor: Corridor, jid: str) -> tuple[float, float, float]:
        """(capacity veh/h, green s, cycle s) of the coordinated stage."""
        plan = self.plans[jid]
        g0, g1 = stage_green(plan, self._stage(corridor, jid))
        g, C = g1 - g0, plan.cycle_s
        return (corridor.saturation_flow_pcu_hr_lane * corridor.lanes * g / C,
                g, C)

    def _demand(self, corridor_id: str, direction: int, t_s: float) -> float:
        prof = self.demand.get((corridor_id, direction))
        return (prof.at(t_s) if prof else 0.0) + self.ledger.extra_vph(
            corridor_id, direction, t_s)

    def _queue(self, corridor: Corridor, direction: int) -> tuple[list[float], float]:
        """Residual queue (vehicles) at each minute of the day, and the
        bottleneck capacity it discharges at."""
        key = (corridor.id, direction)
        hit = self._queue_cache.get(key)
        if hit and hit[0] == self.ledger.version:
            return hit[1], hit[2]
        c_star = min(self._capacity(corridor, j.junction_id)[0]
                     for j in corridor.junctions)
        Q, out = 0.0, []
        for minute in range(1440):
            q = self._demand(corridor.id, direction, minute * 60.0)
            Q = max(0.0, Q + (q - c_star) / 60.0)
            out.append(Q)
        self._queue_cache[key] = (self.ledger.version, out, c_star)
        return out, c_star

    def signal_delay(self, corridor: Corridor, jid: str, direction: int,
                     t_s: float, first: bool = True) -> tuple[float, float, float]:
        """(delay s, expected stops, X) at one signal, excluding the
        residual queue (charged once per trip in _evaluate)."""
        cap, g, C = self._capacity(corridor, jid)
        _, c_star = self._queue(corridor, direction)
        q = self._demand(corridor.id, direction, t_s)
        X = min(q, c_star) / cap           # what actually reaches the line
        gc = g / C
        d1 = 0.5 * C * (1 - gc) ** 2 / (1 - min(1.0, X) * gc)
        T, k = 0.25, 0.5
        I = 1.0 if first else max(0.09, 1 - 0.91 * min(1.0, X) ** 2.68)
        Xc = min(1.0, X)
        d2 = 900 * T * ((Xc - 1) + math.sqrt((Xc - 1) ** 2
                                             + 8 * k * I * Xc / (cap * T)))
        pf = self.pf if self._window(corridor.id, direction, t_s) else 1.0
        p_stop = min(1.0, pf * (1 - gc) / (1 - min(1.0, X) * gc))
        return pf * d1 + d2, p_stop, q / c_star

    def _hold_entry(self, m: TripMatch,
                    t_entry: float) -> Optional[tuple[float, float]]:
        """The held-green window you would be riding if you join the
        corridor at `t_entry`, or None."""
        h = self.holds.get((m.corridor_id, m.direction))
        if h is None:
            return None
        c = self.corridors[m.corridor_id]
        for o, e in hold_eng.windows_at(c, h, m.entry_dist_m):
            if o <= t_entry <= e:
                return o, e
        return None

    def _evaluate(self, m: TripMatch, depart_s: float) -> SlotOption:
        c = self.corridors[m.corridor_id]
        h = self.holds.get((m.corridor_id, m.direction))
        if h is not None:
            t_entry = depart_s + m.access_m / (self.access_speed_kmph * KMPH)
            if self._hold_entry(m, t_entry) is not None:
                t = (t_entry + abs(m.exit_dist_m - m.entry_dist_m)
                     / (h.design_speed_kmph * KMPH)
                     + m.egress_m / (self.access_speed_kmph * KMPH))
                return SlotOption(
                    depart=hhmm(depart_s), depart_s=depart_s, arrive=hhmm(t),
                    travel_time_s=round(t - depart_s, 0), signal_delay_s=0.0,
                    expected_stops=0.0, load=0.0, queue_delay_s=0.0,
                    wave=True, level="free", green=True)
        v = self.speed_limit_kmph * KMPH * self.cruise_factor
        t = depart_s + m.access_m / (self.access_speed_kmph * KMPH)
        pos = m.entry_dist_m
        delay_total = stops = queue_delay = 0.0
        load = 0.0
        for n, jid in enumerate(m.signals):
            jd = next(j.dist_from_start_m for j in c.junctions
                      if j.junction_id == jid)
            t += abs(jd - pos) / v
            pos = jd
            if n == 0:
                # the residual queue stands upstream of the first signal
                # met (all signals share one capacity in v1)
                qs, c_star = self._queue(c, m.direction)
                queue_delay = qs[int((t % 86400) // 60)] / c_star * 3600.0
                t += queue_delay
                stops += queue_delay / self.plans[jid].cycle_s
            d, s, X = self.signal_delay(c, jid, m.direction, t, first=n == 0)
            t += d
            delay_total += d
            stops += s
            load = max(load, X)
        t += abs(m.exit_dist_m - pos) / v
        t += m.egress_m / (self.access_speed_kmph * KMPH)
        return SlotOption(
            depart=hhmm(depart_s), depart_s=depart_s, arrive=hhmm(t),
            travel_time_s=round(t - depart_s, 0),
            signal_delay_s=round(delay_total + queue_delay, 0),
            expected_stops=round(stops, 1), load=round(load, 2),
            queue_delay_s=round(queue_delay, 0),
            wave=self._window(m.corridor_id, m.direction, depart_s) is not None,
            level="jammed" if queue_delay >= 60 else
            "busy" if load >= 0.85 else "free")

    # ------------------------------------------------------------------ #
    # Public API                                                          #
    # ------------------------------------------------------------------ #
    def plan(self, origin: tuple[float, float],
             destination: tuple[float, float],
             earliest_s: float, latest_s: float,
             commit: bool = False) -> TripPlan:
        m = self.match(origin, destination)
        if m is None:
            return TripPlan(ok=False,
                            reason=self._why_no_match(origin, destination))
        if latest_s < earliest_s:
            latest_s += 86400
        step = SLOT_MIN * 60
        first = math.ceil(earliest_s / step) * step
        options = [self._evaluate(m, t)
                   for t in range(int(first), int(latest_s) + 1, step)]
        if not options:
            options = [self._evaluate(m, earliest_s)]
        best = min(options, key=lambda o: (o.travel_time_s, o.depart_s))

        c = self.corridors[m.corridor_id]
        v = self.speed_limit_kmph * KMPH
        notes: list[str] = []
        first_jid = m.signals[0]
        first_j = next(j for j in c.junctions if j.junction_id == first_jid)
        to_first = (m.access_m / (self.access_speed_kmph * KMPH)
                    + abs(first_j.dist_from_start_m - m.entry_dist_m) / v)
        leave_at, waves = best.depart_s, []
        gc = self._green_info(m, best)
        if gc is not None and gc.active:
            lo, hi = parse_hhmm(gc.leave_from), parse_hhmm(gc.leave_to)
            margin = 0.1 * (hi - lo)
            leave_at = min(max(best.depart_s, lo + margin), hi - margin)
            notes.append(
                f"Green corridor: every signal on your way is held green "
                f"for {gc.window_s / 60:.0f} minutes, each opening a little "
                f"later than the one before. Join between {gc.enter_from} "
                f"and {gc.enter_to} and hold about "
                f"{gc.design_speed_kmph:.0f} km/h.")
        elif best.wave:
            plan = self.plans[first_jid]
            stage = first_j.coordinated_stage_id
            t_w = next_green_arrival(plan, stage, best.depart_s + to_first,
                                     lead_s=4.0, guard_s=3.0)
            leave_at = t_w - to_first
            waves = [hhmm(t_w + k * plan.cycle_s, seconds=True)
                     for k in range(3)]
            notes.append(f"The wave repeats every {plan.cycle_s:.0f} s. "
                         f"Miss one and the next costs you about a minute, "
                         f"not the trip.")
        else:
            notes.append("No green window runs in your direction at this "
                         "time. Speed advice on the road will still cut "
                         "stops; it cannot create a wave.")
        degraded = [jid for jid in m.signals
                    if self.mode_of(jid) != DegradedMode.CENTRAL_PLAN]
        if degraded:
            notes.append(f"{len(degraded)} signal(s) on the way are under "
                         f"local control right now. The estimate assumes "
                         f"their central plan.")
        prof = self.demand.get((m.corridor_id, m.direction))
        if prof is None or prof.source.startswith("placeholder"):
            notes.append("Demand by time of day is a placeholder profile, "
                         "not counted traffic.")
        if commit:
            self.ledger.add(m.corridor_id, m.direction, best.depart_s)

        free = self._free_flow_s(m)
        if gc is not None and gc.active:
            # recompute the per-signal table for the refined leave time
            gc = self._green_info(m, best, leave_at=leave_at)
        return TripPlan(ok=True, match=m, options=options, best=best,
                        leave_at=hhmm(leave_at, seconds=True),
                        wave_at_first_signal=waves,
                        first_signal=first_j.name or first_jid,
                        free_flow_s=round(free, 0), notes=notes,
                        green_corridor=gc,
                        windows_today=self._windows_today(m))

    # ------------------------------------------------------------------ #
    # Green corridor (concept 1)                                          #
    # ------------------------------------------------------------------ #
    def _windows_today(self, m: TripMatch) -> list[dict]:
        h = self.holds.get((m.corridor_id, m.direction))
        if h is None:
            return []
        c = self.corridors[m.corridor_id]
        acc = m.access_m / (self.access_speed_kmph * KMPH)
        return [{"enter_from": hhmm(o, seconds=True),
                 "enter_to": hhmm(e, seconds=True),
                 "leave_from": hhmm(o - acc, seconds=True),
                 "leave_to": hhmm(e - acc, seconds=True)}
                for o, e in hold_eng.windows_at(c, h, m.entry_dist_m)]

    def _green_info(self, m: TripMatch, best: SlotOption,
                    leave_at: Optional[float] = None
                    ) -> Optional[GreenCorridorInfo]:
        h = self.holds.get((m.corridor_id, m.direction))
        if h is None or not best.green:
            return None
        c = self.corridors[m.corridor_id]
        acc = m.access_m / (self.access_speed_kmph * KMPH)
        depart = best.depart_s if leave_at is None else leave_at
        t_e = depart + acc
        win = self._hold_entry(m, t_e)
        if win is None:
            return None
        o, e = win
        v = h.design_speed_kmph * KMPH
        by_id = {j.junction_id: j for j in c.junctions}
        reach = max(abs(by_id[j].dist_from_start_m - m.entry_dist_m)
                    for j in m.signals)
        lo, hi = hold_eng.speed_band(h.length_s, t_e - o, reach,
                                     h.design_speed_kmph,
                                     self.speed_limit_kmph)
        passes = []
        for jid in m.signals:
            j = by_id[jid]
            jo, je = next((wo, we) for wo, we in self._hold_win[
                (m.corridor_id, m.direction)][jid] if abs(wo - o - (
                    hold_eng.offset_s(c, h, j.dist_from_start_m)
                    - hold_eng.offset_s(c, h, m.entry_dist_m))) < 1.0)
            arr = t_e + abs(j.dist_from_start_m - m.entry_dist_m) / v
            passes.append({"junction_id": jid, "name": j.name or jid,
                           "opens": hhmm(jo, seconds=True),
                           "closes": hhmm(je, seconds=True),
                           "open_s": jo, "close_s": je, "arrive_s": arr,
                           "dist_m": round(abs(j.dist_from_start_m
                                               - m.entry_dist_m)),
                           "you_arrive": hhmm(arr, seconds=True)})
        first = by_id[m.signals[0]]
        return GreenCorridorInfo(
            active=True, enter_from=hhmm(o, seconds=True),
            enter_to=hhmm(e, seconds=True),
            leave_from=hhmm(o - acc, seconds=True),
            leave_to=hhmm(e - acc, seconds=True), window_s=h.length_s,
            design_speed_kmph=h.design_speed_kmph,
            speed_lo_kmph=round(lo), speed_hi_kmph=round(hi),
            entry_signal=first.name or first.junction_id, passes=passes,
            approved_by=h.approved_by,
            cross_cost="Cross streets wait the whole window. See /holds "
                       "for the queue it builds.")

    def _advise_hold(self, corridor_id: str, direction: int, j,
                     dist_m: float, now_s: float,
                     v_min_kmph: float = 20.0, guard_s: float = 5.0
                     ) -> Optional[SpeedAdvice]:
        """If a held-green window can be met at this signal, say how.
        None means 'no hold applies here': the normal cycle advice runs."""
        h = self.holds.get((corridor_id, direction))
        if h is None or self.mode_of(j.junction_id) != DegradedMode.CENTRAL_PLAN:
            return None
        wins = self._hold_win[(corridor_id, direction)][j.junction_id]
        base = dict(junction_id=j.junction_id, junction_name=j.name,
                    distance_m=round(dist_m, 1))
        for o, e in wins:
            if o <= now_s <= e and dist_m < 20.0:
                return SpeedAdvice(
                    **base, signal_state="green", seconds_to_change=round(e - now_s, 1),
                    action="at_signal", arrive_in_s=0.0,
                    message="Green corridor. At the signal: follow the lamp.")
        v_max = self.speed_limit_kmph * KMPH
        v_lo = v_min_kmph * KMPH
        v_d = h.design_speed_kmph * KMPH
        for o, e in wins:
            if e - guard_s <= now_s + dist_m / v_max:
                continue                      # cannot make this one
            earliest, latest = now_s + dist_m / v_max, now_s + dist_m / v_lo
            if o + guard_s > latest:
                return None                   # too early; a normal cycle applies
            target = min(max(now_s + dist_m / v_d, o + guard_s), e - guard_s)
            target = max(target, earliest)
            speed = min(max(dist_m / max(target - now_s, 1e-6), v_lo), v_max)
            arrive = now_s + dist_m / speed
            if not (o + guard_s - 1.0 <= arrive <= e - guard_s + 1.0):
                return None
            kmph = round(speed / KMPH)
            return SpeedAdvice(
                **base, signal_state="green" if o <= now_s else "red",
                seconds_to_change=round(e - now_s, 1), action="green_corridor",
                advised_speed_kmph=float(kmph), arrive_in_s=round(arrive - now_s, 1),
                message=f"Green corridor: hold {kmph} km/h. This signal is "
                        f"held green {hhmm(o, seconds=True)} to "
                        f"{hhmm(e, seconds=True)}. Advisory only: the lamp "
                        f"decides.")
        return None

    def _free_flow_s(self, m: TripMatch) -> float:
        return ((m.access_m + m.egress_m) / (self.access_speed_kmph * KMPH)
                + abs(m.exit_dist_m - m.entry_dist_m)
                / (self.speed_limit_kmph * KMPH * self.cruise_factor))

    def advise(self, corridor_id: str, direction: int, dist_m: float,
               now_s: float, lookahead: int = 3,
               queue_clear_s: float = 4.0) -> list[SpeedAdvice]:
        """Advice for the next signal, plus a preview of the ones after
        (assuming the first piece of advice is followed)."""
        c = self.corridors[corridor_id]
        ahead = [j for j in c.junctions
                 if (j.dist_from_start_m - dist_m) * direction > 0]
        ahead.sort(key=lambda j: (j.dist_from_start_m - dist_m) * direction)
        out: list[SpeedAdvice] = []
        pos, t = dist_m, now_s
        for j in ahead[:lookahead]:
            held = self._advise_hold(corridor_id, direction, j,
                                     abs(j.dist_from_start_m - pos), t)
            if held is not None:
                a = held
                if out:
                    a.distance_m = round(abs(j.dist_from_start_m - dist_m), 1)
                out.append(a)
                t += a.arrive_in_s or 0.0
                pos = j.dist_from_start_m
                continue
            a = glosa_advise(abs(j.dist_from_start_m - pos), t,
                             self.plans[j.junction_id],
                             j.coordinated_stage_id, self.speed_limit_kmph,
                             junction_name=j.name,
                             queue_clear_s=queue_clear_s,
                             mode=self.mode_of(j.junction_id))
            if out:                     # preview rows report from "now"
                a.distance_m = round(abs(j.dist_from_start_m - dist_m), 1)
            out.append(a)
            if a.action == "no_advice":
                break
            v = self.speed_limit_kmph * KMPH
            leg = abs(j.dist_from_start_m - pos)
            t = (t + a.arrive_in_s if a.arrive_in_s is not None
                 else t + leg / v + a.expected_wait_s)
            pos = j.dist_from_start_m
        return out
