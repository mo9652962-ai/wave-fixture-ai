"""Regression checks using KiCad artwork with all identifying filenames removed."""

from pathlib import Path

import pytest

from fixture_phase1 import parse_drills_regex, parse_gerber
from fixture_phase2 import layer_pts_from_files


def test_renamed_kicad_layers(tmp_path):
    case = Path(__file__).parents[1] / "cases" / "case_002_aircon_kicad"
    layers = sorted(case.glob("*.g*"))
    assert layers
    for i, path in enumerate(layers):
        (tmp_path / f"{i}.GBR").write_bytes(path.read_bytes())
    original, _ = parse_gerber(str(case))
    renamed, _ = parse_gerber(str(tmp_path))
    assert len(renamed) == len(original) > 0
    assert renamed[0].equals(original[0])
    for key in ("top mask", "bottom mask"):
        reference = layer_pts_from_files(str(case), key)
        assert reference
        assert layer_pts_from_files(str(tmp_path), key) == reference


def test_ambiguous_profiles_rejected(tmp_path):
    case = Path(__file__).parents[1] / "cases" / "case_002_aircon_kicad"
    original = next(case.glob("*.gm1")).read_bytes()
    for name in ("a.gbr", "b.gbr"):
        (tmp_path / name).write_bytes(original)
    with pytest.raises(ValueError, match="a.gbr.*b.gbr"):
        parse_gerber(str(tmp_path))


def test_mask_material_cannot_be_used_as_openings(tmp_path):
    (tmp_path / "conflict.gbr").write_text(
        "%TF.FileFunction,Soldermask,Bot*%\n%TF.FilePolarity,Positive*%\nM02*\n"
    )
    with pytest.raises(ValueError, match="FilePolarity"):
        layer_pts_from_files(str(tmp_path), "bottom mask")


def test_inch_mask_with_misleading_filename(tmp_path):
    (tmp_path / "wrong.gbs").write_text(
        "%TF.FileFunction,Soldermask,Top*%\n%TF.FilePolarity,Negative*%\n"
        "%FSLAX25Y25*%\n%MOIN*%\n%ADD10C,0.050*%\nD10*\nX100000Y50000D03*\nM02*\n"
    )
    assert layer_pts_from_files(str(tmp_path), "bottom mask") == []
    points = layer_pts_from_files(str(tmp_path), "top mask")
    assert points[0] == pytest.approx((25.4, 12.7, 1.27))


def test_kicad_comment_attributes(tmp_path):
    (tmp_path / "part.ger").write_text(
        "G04 #@! TF.FileFunction,Legend,Bot*\n"
        "%FSLAX46Y46*%\n%MOMM*%\n%ADD10C,1.2*%\nD10*\nX3000000Y4000000D03*\nM02*\n"
    )
    assert layer_pts_from_files(str(tmp_path), "bottom silk") == [(3, 4, 1.2)]


def test_legacy_circuit_agent_metric_drill_positions(tmp_path):
    (tmp_path / "board.drl").write_text(
        "M48\n; FORMAT={3:3}\nMETRIC,TZ\nT01C3.200\n%\nG90\nG05\nT01\n"
        "X003500Y003500\nX071500Y051500\nM30\n"
    )
    assert parse_drills_regex(tmp_path) == [(3.5, 3.5, 3.2), (71.5, 51.5, 3.2)]
