"""A city pack: everything that makes this deployment one city and not another.

    cities/<id>/city.json       this file's schema
    cities/<id>/data/           road graph and signal list (see tools/new_city.py)
    cities/<id>/replays/        recorded SUMO replays for the /compare page

Choose the active pack with `python run_app.py --city <id>` or the
SCCP_CITY environment variable (an id under cities/, or a folder path).

Values that decide safety carry a source and a `confirmed` flag. The app
runs on unconfirmed values (it must, to be demonstrable), but it says so
everywhere, and only a named person can confirm one, never an assistant.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Optional

from pydantic import BaseModel, Field, model_validator

from .models.safety import SafetyEnvelope

ROOT = Path(__file__).resolve().parent.parent
CITIES = ROOT / "cities"


class Sourced(BaseModel):
    """A number somebody has to stand behind."""
    value: float
    source: str = Field("", description="Where it comes from: a standard, a "
                        "circular, a survey, or 'default' for a shipped value.")
    confirmed: bool = False
    confirmed_by: str = ""


class Point(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)


class Bounds(BaseModel):
    south: float
    north: float
    west: float
    east: float

    @model_validator(mode="after")
    def _ordered(self):
        if not (self.south < self.north and self.west < self.east):
            raise ValueError("bounds need south < north and west < east")
        return self

    def contains(self, p: Point) -> bool:
        return self.south <= p.lat <= self.north and self.west <= p.lon <= self.east


SAFETY_KEYS = {
    "min_green_s": "Shortest green any stage may have",
    "min_amber_s": "Shortest amber",
    "min_all_red_s": "Shortest all-red between stages",
    "max_green_s": "Longest green any stage may have",
    "max_cycle_s": "Longest signal cycle",
    "pedestrian_min_green_s": "Green a pedestrian stage must cover",
    "max_hold_s": "Longest a corridor may be held green",
    "recovery_s": "Gap between two held windows so side streets can clear",
}
_SAFETY_DEFAULTS = {"min_green_s": 7, "min_amber_s": 3, "min_all_red_s": 1,
                    "max_green_s": 120, "max_cycle_s": 180,
                    "pedestrian_min_green_s": 12, "max_hold_s": 900,
                    "recovery_s": 300}


def _default_safety() -> dict[str, Sourced]:
    return {k: Sourced(value=v, source="default") for k, v in _SAFETY_DEFAULTS.items()}


class Traffic(BaseModel):
    design_speed_kmph: float = Field(40.0, gt=5, le=100)
    hold_speed_kmph: float = Field(35.0, gt=5, le=100)
    saturation_flow_pcu_hr_lane: float = Field(1650.0, gt=300, le=2400)
    lanes_default: int = Field(2, ge=1, le=6)
    plan_main_vph: float = Field(1400.0, gt=0, description="Design flow on the main stage used to compute timing plans")
    plan_cross_vph: float = Field(450.0, ge=0, description="Design flow on the side-street stage used to compute timing plans")
    main_vph: float = Field(1800.0, gt=0, le=6000)
    cross_vph: float = Field(450.0, ge=0, le=3000)
    am_peak_vph: float = Field(2050.0, gt=0)
    pm_peak_vph: float = Field(1400.0, gt=0)
    placeholder: bool = Field(True, description="True until these come from "
                              "counts. The console says so wherever it uses them.")
    source: str = "shipped defaults"


class Controllers(BaseModel):
    adapter: str = Field("mock", description="mock | sumo")
    settings: dict[str, Any] = Field(default_factory=dict)


class People(BaseModel):
    authors: list[str] = Field(default_factory=list)
    approvers: list[str] = Field(default_factory=list)


class DemoPath(BaseModel):
    id: str = Field(pattern=r"^[A-Za-z0-9_-]{2,24}$")
    name: str
    start: Point
    end: Point
    first_open: str = Field("07:30", pattern=r"^\d{1,2}:\d{2}$")


class DataFiles(BaseModel):
    roads: str = "data/roads.json.gz"
    signals: str = "data/signals.json"
    replays: str = "replays"
    legacy: str = "legacy"
    signals_source: str = Field("osm", description="osm | authority")


class CityPack(BaseModel):
    id: str = Field(pattern=r"^[a-z0-9_-]{2,32}$")
    name: str
    country: str = ""
    authority: str = Field("", description="Who controls the signals")
    timezone: str = "UTC"
    drive_side: str = Field("left", pattern="^(left|right)$")
    bounds: Bounds
    center: Optional[Point] = None
    data: DataFiles = Field(default_factory=DataFiles)
    safety: dict[str, Sourced] = Field(default_factory=_default_safety)
    traffic: Traffic = Field(default_factory=Traffic)
    controllers: Controllers = Field(default_factory=Controllers)
    people: People = Field(default_factory=People)
    demo_paths: list[DemoPath] = Field(default_factory=list)
    legacy_demo_sites: bool = False
    notes: str = ""

    root: Path = Field(default=Path("."), exclude=True)

    @model_validator(mode="after")
    def _check(self):
        bad = set(self.safety) - set(SAFETY_KEYS)
        if bad:
            raise ValueError(f"unknown safety keys: {sorted(bad)}")
        for k in SAFETY_KEYS:
            self.safety.setdefault(k, Sourced(value=_SAFETY_DEFAULTS[k], source="default"))
        if self.center is None:
            self.center = Point(lat=(self.bounds.south + self.bounds.north) / 2,
                                lon=(self.bounds.west + self.bounds.east) / 2)
        for d in self.demo_paths:
            for p in (d.start, d.end):
                if not self.bounds.contains(p):
                    raise ValueError(f"demo path {d.id} has a point outside the "
                                     "city bounds")
        # build the envelope once so an impossible set fails at load, not mid-shift
        self.envelope()
        return self

    # ------------------------------------------------------------------
    def envelope(self) -> SafetyEnvelope:
        s = {k: v.value for k, v in self.safety.items() if k != "recovery_s"}
        return SafetyEnvelope(**s)

    @property
    def recovery_s(self) -> float:
        return self.safety["recovery_s"].value

    def path(self, rel: str) -> Path:
        return self.root / rel

    @property
    def replays_dir(self) -> Path:
        return self.path(self.data.replays)

    @property
    def legacy_dir(self) -> Path:
        return self.path(self.data.legacy)

    def public(self) -> dict:
        """What the browser pages need."""
        return {"id": self.id, "name": self.name, "authority": self.authority,
                "drive_side": self.drive_side,
                "center": self.center.model_dump(),
                "bounds": self.bounds.model_dump(),
                "design_speed_kmph": self.traffic.design_speed_kmph,
                "hold_speed_kmph": self.traffic.hold_speed_kmph,
                "main_vph": self.traffic.main_vph,
                "cross_vph": self.traffic.cross_vph,
                "max_hold_s": self.safety["max_hold_s"].value,
                "recovery_s": self.recovery_s,
                "traffic_placeholder": self.traffic.placeholder,
                "unconfirmed_safety": sorted(k for k, v in self.safety.items()
                                             if not v.confirmed)}


# ---------------------------------------------------------------------- #
def resolve(spec: str) -> Path:
    p = Path(spec)
    if (p / "city.json").is_file():
        return p
    if (CITIES / spec / "city.json").is_file():
        return CITIES / spec
    raise FileNotFoundError(f"no city pack {spec!r}: looked for "
                            f"{p / 'city.json'} and {CITIES / spec / 'city.json'}")


def load_city(spec: str | Path) -> CityPack:
    root = resolve(str(spec))
    raw = json.loads((root / "city.json").read_text(encoding="utf-8"))
    c = CityPack.model_validate(raw)
    c.root = root
    return c


def save_city(c: CityPack) -> None:
    f = c.root / "city.json"
    if f.exists():
        (c.root / "city.json.bak").write_text(f.read_text(encoding="utf-8"),
                                              encoding="utf-8")
    f.write_text(json.dumps(c.model_dump(mode="json"), indent=2) + "\n",
                 encoding="utf-8")


def available() -> list[str]:
    return sorted(p.parent.name for p in CITIES.glob("*/city.json"))


_ACTIVE: Optional[CityPack] = None


def get_city() -> CityPack:
    global _ACTIVE
    if _ACTIVE is None:
        spec = os.environ.get("SCCP_CITY") or "bengaluru"
        _ACTIVE = load_city(spec)
    return _ACTIVE


def set_city(c: Optional[CityPack | str]) -> Optional[CityPack]:
    global _ACTIVE
    _ACTIVE = load_city(c) if isinstance(c, str) else c
    return _ACTIVE
