import pytest
from pydantic import ValidationError

from sccp.models import (ConflictMatrix, Movement, SafetyEnvelope, Stage,
                         TimingPlan)


def mk_movements():
    return [
        Movement(id="NB_TH", approach_bearing_deg=180),
        Movement(id="SB_TH", approach_bearing_deg=0),
        Movement(id="EB_TH", approach_bearing_deg=270),
        Movement(id="WB_TH", approach_bearing_deg=90),
    ]


def mk_plan(**over):
    kw = dict(
        junction_id="J1",
        movements=mk_movements(),
        stages=[
            Stage(id="S1", movement_ids=["NB_TH", "SB_TH"], green_s=30),
            Stage(id="S2", movement_ids=["EB_TH", "WB_TH"], green_s=22),
        ],
        cycle_s=60.0,  # 30+4 + 22+4
        conflicts=ConflictMatrix.standard_crossroads(),
    )
    kw.update(over)
    return TimingPlan(**kw)


def test_valid_plan_passes():
    p = mk_plan()
    assert p.cycle_s == 60.0
    assert len(p.checksum()) == 16


def test_cycle_mismatch_rejected():
    with pytest.raises(ValidationError, match="stage durations sum"):
        mk_plan(cycle_s=90.0)


def test_conflicting_movements_in_one_stage_rejected():
    with pytest.raises(ValidationError, match="conflicting movements"):
        mk_plan(stages=[
            Stage(id="S1", movement_ids=["NB_TH", "EB_TH"], green_s=30),
            Stage(id="S2", movement_ids=["SB_TH", "WB_TH"], green_s=22),
        ])


def test_min_green_enforced():
    with pytest.raises(ValidationError, match="< minimum"):
        mk_plan(stages=[
            Stage(id="S1", movement_ids=["NB_TH", "SB_TH"], green_s=4),
            Stage(id="S2", movement_ids=["EB_TH", "WB_TH"], green_s=48),
        ])


def test_amber_below_irc_floor_rejected_at_field_level():
    with pytest.raises(ValidationError):
        Stage(id="S1", movement_ids=["NB_TH"], green_s=20, amber_s=2.0)


def test_unserved_movement_rejected():
    with pytest.raises(ValidationError, match="never served"):
        mk_plan(stages=[
            Stage(id="S1", movement_ids=["NB_TH", "SB_TH"], green_s=52),
        ], cycle_s=56.0)


def test_offset_must_be_modular():
    with pytest.raises(ValidationError, match="offset_s must be"):
        mk_plan(offset_s=61.0)


def test_green_at_respects_offset():
    p = mk_plan(offset_s=10.0)
    # S1 green occupies [0,30) of the cycle; with offset 10 -> [10,40)
    assert p.green_at(10.0, "S1")
    assert p.green_at(39.9, "S1")
    assert not p.green_at(41.0, "S1")
    assert not p.green_at(9.0, "S1")


def test_standard_crossroads_matrix_geometry():
    m = ConflictMatrix.standard_crossroads()
    assert m.conflicts("NB_TH", "EB_TH")       # cross streets
    assert not m.conflicts("NB_TH", "SB_TH")   # opposing throughs OK
    assert m.conflicts("NB_RT", "SB_TH")       # right crosses opposing through
    assert not m.conflicts("NB_RT", "SB_RT")   # diagonal rights OK
