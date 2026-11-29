import pytest

from core.fold_geometry import (
    FoldSpec,
    fold_lines_trim_mm,
    orient_trim,
    panel_widths_mm,
    resolve_axis,
    sheet_layout,
    validate_lines_mm,
)


def _approx(values):
    return pytest.approx(list(values), abs=1e-9)


def test_resolve_axis_divides_the_long_side_and_square_is_width():
    assert resolve_axis(None, 297, 210) == "width"
    assert resolve_axis(None, 210, 297) == "height"
    assert resolve_axis(None, 150, 150) == "width"
    assert resolve_axis("height", 297, 210) == "height"
    with pytest.raises(ValueError):
        resolve_axis("diagonal", 297, 210)


def test_c_fold_example_from_the_plan():
    spec = FoldSpec("c-fold", 2)
    assert panel_widths_mm("c-fold", 2, 297) == _approx([97, 99, 101])
    assert fold_lines_trim_mm(spec, 297) == _approx([97, 196])

    layout = sheet_layout((301, 214), (297, 210), spec)
    assert layout.axis == "width"
    assert layout.trim_box_mm == (2.0, 2.0, 299.0, 212.0)
    assert layout.lines_mm == _approx([99, 198])
    assert [list(p) for p in layout.panels_mm] == [[2, 99], [99, 198], [198, 299]]
    assert layout.trim_lines_mm == _approx([97, 196])

    horizontal = sheet_layout((301, 214), (297, 210), FoldSpec("c-fold", 2, axis="height"))
    assert horizontal.trim_lines_mm == _approx([68, 138])
    assert horizontal.lines_mm == _approx([70, 140])
    assert [b - a for a, b in horizontal.panels_mm] == _approx([68, 70, 72])


def test_portrait_sheet_gets_horizontal_lines():
    layout = sheet_layout((214, 301), (210, 297), FoldSpec("c-fold", 2))
    assert layout.axis == "height"
    assert layout.lines_mm == _approx([99, 198])
    assert layout.trim_box_mm == (2.0, 2.0, 212.0, 299.0)


def test_rotated_name_format_is_oriented_to_the_sheet():
    assert orient_trim((50, 90), (94, 54)) == (90, 50)
    assert orient_trim((90, 50), (94, 54)) == (90, 50)
    assert orient_trim(None, (94, 54)) == (94, 54)
    layout = sheet_layout((94, 54), (50, 90), FoldSpec("half-fold"))
    assert layout.trim_box_mm == (2.0, 2.0, 92.0, 52.0)
    assert layout.axis == "width"
    assert layout.lines_mm == _approx([47])


def test_square_sheet_uses_width():
    layout = sheet_layout((154, 154), (150, 150), FoldSpec("z-fold", 2))
    assert layout.axis == "width"
    assert layout.lines_mm == _approx([52, 102])


def test_without_trim_the_whole_sheet_is_the_trim():
    layout = sheet_layout((300, 100), None, FoldSpec("half-fold"))
    assert layout.trim_box_mm == (0.0, 0.0, 300.0, 100.0)
    assert layout.lines_mm == _approx([150])


def test_trim_larger_than_sheet_falls_back_to_sheet_on_that_axis():
    layout = sheet_layout((300, 214), (310, 210), FoldSpec("half-fold"))
    assert layout.trim_box_mm == (0.0, 2.0, 300.0, 212.0)
    assert layout.lines_mm == _approx([150])


@pytest.mark.parametrize(
    ("count", "span", "widths"),
    [
        (1, 200, [98, 102]),
        (2, 297, [97, 99, 101]),
        (3, 400, [96, 98, 100, 106]),
        # 6 panels: (5-i)*2-2 = 8, 6, 4, 2, 0 mm narrower, the rest to the last.
        (5, 600, [92, 94, 96, 98, 100, 120]),
    ],
)
def test_c_fold_formula(count, span, widths):
    assert panel_widths_mm("c-fold", count, span) == _approx(widths)
    assert sum(panel_widths_mm("c-fold", count, span)) == pytest.approx(span)


def test_c_fold_four_folds():
    widths = panel_widths_mm("c-fold", 4, 500)
    # 5 panels of 100: (4-i)*2-2 = 6, 4, 2, 0 mm narrower.
    assert widths == _approx([94, 96, 98, 100, 112])


def test_z_fold_gate_fold_crease_and_half_fold():
    assert fold_lines_trim_mm(FoldSpec("z-fold", 2), 297) == _approx([99, 198])
    assert fold_lines_trim_mm(FoldSpec("gate-fold"), 400) == _approx([100, 300])
    assert FoldSpec("gate-fold", 5).count == 2
    assert fold_lines_trim_mm(FoldSpec("crease", 3), 200) == _approx([50, 100, 150])
    assert fold_lines_trim_mm(FoldSpec("half-fold", 7), 210) == _approx([105])


def test_back_is_mirrored_by_default_and_optionally_not():
    spec = FoldSpec("c-fold", 2)
    assert fold_lines_trim_mm(spec, 297, "back") == _approx([101, 200])
    flat = FoldSpec("c-fold", 2, back_mirrored=False)
    assert fold_lines_trim_mm(flat, 297, "back") == _approx([97, 196])
    back = sheet_layout((301, 214), (297, 210), spec, side="back")
    assert back.side == "back"
    assert back.lines_mm == _approx([103, 202])
    assert [b - a for a, b in back.panels_mm] == _approx([101, 99, 97])


def test_manual_lines_are_used_and_mirrored():
    spec = FoldSpec("c-fold", 2, axis="height", lines_mm=(60, 130))
    face = sheet_layout((301, 214), (297, 210), spec)
    assert face.lines_custom is True
    assert face.lines_mm == _approx([62, 132])
    back = sheet_layout((301, 214), (297, 210), spec, side="back")
    assert back.lines_mm == _approx([82, 152])  # 210 - 130 + 2, 210 - 60 + 2


def test_manual_lines_not_fitting_a_side_fall_back_to_calculated():
    # 250 mm fits the 297 mm face side but not the 210 mm width of this picture.
    spec = FoldSpec("half-fold", axis="width", lines_mm=(250,))
    layout = sheet_layout((214, 301), (210, 297), spec)
    assert layout.lines_custom is False
    assert layout.lines_mm == _approx([107])


@pytest.mark.parametrize(
    ("lines", "message"),
    [
        ((100,), "нужно линий: 2"),
        ((150, 100), "по возрастанию"),
        ((0, 100), "выходит за обрезной формат"),
        ((100, 297), "выходит за обрезной формат"),
        ((3, 100), "уже 5 мм"),
        ((100, 103), "уже 5 мм"),
        ((100, 294), "уже 5 мм"),
        (("a", 100), "числами"),
    ],
)
def test_invalid_manual_lines_raise_russian_errors(lines, message):
    with pytest.raises(ValueError, match=message):
        validate_lines_mm(lines, 2, 297)


def test_valid_manual_lines():
    assert validate_lines_mm([5, 100.5], 2, 297) == (5.0, 100.5)
    assert validate_lines_mm([292], 1, 297) == (292.0,)


def test_spec_validation():
    with pytest.raises(ValueError, match="Неизвестный тип"):
        FoldSpec("window")
    with pytest.raises(ValueError, match="от 1 до 10"):
        FoldSpec("z-fold", 11)
    with pytest.raises(ValueError, match="от 1 до 10"):
        FoldSpec("crease", 0)
    with pytest.raises(ValueError, match="ось"):
        FoldSpec("z-fold", 2, axis="x")
    with pytest.raises(ValueError, match="нужно линий: 1"):
        FoldSpec("half-fold", lines_mm=(10, 20))
    spec = FoldSpec.from_mapping(
        {"type": "c-fold", "count": 2, "axis": None, "lines_mm": [68, 138], "back_mirrored": True}
    )
    assert spec == FoldSpec("c-fold", 2, None, (68.0, 138.0), True)
    assert spec.to_dict() == {
        "type": "c-fold", "count": 2, "axis": None, "lines_mm": [68.0, 138.0], "back_mirrored": True,
    }
    assert FoldSpec.from_mapping({"type": "gate-fold"}).count == 2


def test_safe_boxes_are_inside_panels_and_trim():
    layout = sheet_layout((301, 214), (297, 210), FoldSpec("c-fold", 2), safe_zone_mm=4)
    assert [list(box) for box in layout.safe_boxes_mm] == [
        [4, 4, 95, 210],
        [103, 4, 194, 210],
        [202, 4, 297, 210],
    ]
    # Bleed wider than the safe zone: the outer boundary is the trim edge.
    wide = sheet_layout((310, 220), (297, 210), FoldSpec("half-fold"), safe_zone_mm=4)
    assert wide.safe_boxes_mm[0][:2] == (6.5, 5.0)


def test_layout_serializes_for_the_dto():
    data = sheet_layout((301, 214), (297, 210), FoldSpec("c-fold", 2)).to_dict()
    assert data == {
        "side": "face",
        "sheet_mm": [301.0, 214.0],
        "trim_box_mm": [2.0, 2.0, 299.0, 212.0],
        "safe_zone_mm": 4.0,
        "axis": "width",
        "lines_mm": [99.0, 198.0],
        "panels_mm": [[2.0, 99.0], [99.0, 198.0], [198.0, 299.0]],
        "safe_boxes_mm": [[4.0, 4.0, 95.0, 210.0], [103.0, 4.0, 194.0, 210.0], [202.0, 4.0, 297.0, 210.0]],
        "lines_custom": False,
    }
