"""Лестница коррекции размера: без растяжения и ужатия, порядок способов PDF, пометка size_fix."""

from __future__ import annotations

import json
import math
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pymupdf
import pytest

from config.profiles import DEFAULT_SHRINK_AUTO_MAX_MM, get_profile
from processing.batch_processor import BatchProcessor
from processing.models import FileCheck, make_size_fix
from processing.pdf_resize_policy import (
    METHOD_CANVAS,
    METHOD_REVEAL,
    METHOD_SHRINK,
    MAX_VARIABLE_LENGTH,
    PdfResizeLimits,
    build_resize_quickfix,
    plan_pdf_page_resize,
    quickfix_variable,
)
from processing.resample_policy import ResampleDecision, analyze_resample
from services.dto import file_check_to_dto

PT = 72 / 25.4
TARGET = (94.0, 54.0)
LIMITS = PdfResizeLimits(
    min_dpi=250, metadata_tolerance_mm=0.1, auto_mm=4.0, confirm_mm=10.0,
    stretch_auto_pct=1.0, stretch_confirm_pct=3.0, shrink_auto_mm=2.0,
)


def _pdf_plan(actual, expected=TARGET, dpi=math.inf, hidden=(), limits=LIMITS):
    return plan_pdf_page_resize(actual, expected, dpi, limits, hidden)


# --- правило уменьшения: растр ------------------------------------------------

def test_profile_default_and_correction_limit_keep_shrink_limit() -> None:
    profile = get_profile("digital")
    assert profile.shrink_auto_mm == DEFAULT_SHRINK_AUTO_MAX_MM == 2.0
    assert profile.with_correction_limit(1.5, 3.0).shrink_auto_mm == 2.0
    assert replace(profile, shrink_auto_mm=5.0).with_correction_limit(1.0).shrink_auto_mm == 5.0


def test_shrink_up_to_two_mm_is_automatic() -> None:
    plan = analyze_resample((96.0, 56.0), TARGET, (300.0, 300.0))
    assert plan.scale < 1
    assert plan.decision == ResampleDecision.AUTO_CORRECT


def test_shrink_over_two_mm_needs_confirmation() -> None:
    plan = analyze_resample((96.5, 56.5), TARGET, (300.0, 300.0))
    assert plan.decision == ResampleDecision.ASK_CONFIRMATION
    assert "уменьшение на 2.5 мм больше предела авто 2.0 мм" in plan.reason
    assert "подтверждение" in plan.reason


def test_low_dpi_source_rescued_by_shrink_stays_automatic() -> None:
    # 188x108 мм при 150 DPI — тот же макет 94x54 при 300 DPI с неверными метаданными.
    plan = analyze_resample((188.0, 108.0), TARGET, (150.0, 150.0))
    assert plan.decision == ResampleDecision.AUTO_CORRECT
    assert min(plan.effective_dpi) == pytest.approx(300.0)
    assert "поднимает разрешение" in plan.reason


def test_low_dpi_source_not_rescued_is_still_rejected() -> None:
    plan = analyze_resample((188.0, 108.0), TARGET, (100.0, 100.0))
    assert plan.decision == ResampleDecision.REJECT


def test_large_high_dpi_shrink_needs_confirmation_and_rule_can_be_disabled() -> None:
    # 100x58 → 94x54: уменьшение на 6% (6 мм) — больше авто, меньше предела 10%.
    assert analyze_resample((100.0, 58.0), TARGET, (300.0, 300.0)).decision == (
        ResampleDecision.ASK_CONFIRMATION
    )
    assert analyze_resample(
        (100.0, 58.0), TARGET, (300.0, 300.0), shrink_auto_mm=None
    ).decision == ResampleDecision.AUTO_CORRECT


def test_shrink_over_ten_percent_is_rejected_as_another_format() -> None:
    # Комплект 26296412: A3 (297x420, 300 DPI) в заказе A4 — ошибка размера, не коррекция.
    plan = analyze_resample((297.0, 420.0), (214.0, 301.0), (300.0, 300.0), allow_rotation=False)
    assert plan.decision == ResampleDecision.REJECT
    assert "уменьшение на 28% больше предела 10%" in plan.reason
    assert "пришлите макет нужного размера" in plan.reason
    # Вдвое больше при 300 DPI — тоже отказ; предел можно выключить.
    assert analyze_resample((188.0, 108.0), TARGET, (300.0, 300.0)).decision == ResampleDecision.REJECT
    assert analyze_resample(
        (188.0, 108.0), TARGET, (300.0, 300.0), shrink_confirm_pct=None
    ).decision == ResampleDecision.ASK_CONFIRMATION


def test_crop_confirmation_is_tightened_to_reject_by_big_shrink() -> None:
    # Обрезка 6 мм сама просила бы подтверждения, но уменьшение на 15% — отказ.
    plan = analyze_resample((110.0, 70.0), TARGET, (300.0, 300.0))
    assert plan.decision == ResampleDecision.REJECT


def test_profile_shrink_confirm_limit_defaults_to_ten_percent() -> None:
    assert get_profile("digital").shrink_confirm_pct == 10.0


def test_enlargement_and_crop_limits_are_not_affected() -> None:
    assert analyze_resample((92.0, 52.0), TARGET, (300.0, 300.0)).decision == (
        ResampleDecision.AUTO_CORRECT
    )
    # Обрезка 5 мм — подтверждение по пределу обрезки, как и раньше.
    plan = analyze_resample((94.0, 59.0), TARGET, (300.0, 300.0))
    assert plan.decision == ResampleDecision.ASK_CONFIRMATION
    assert "обрезка" in plan.reason


# --- правило уменьшения и порядок способов: PDF --------------------------------

def test_vector_pdf_small_oversize_is_automatic_crop() -> None:
    plan = _pdf_plan((96.0, 56.0))
    assert (plan.method, plan.decision) == (METHOD_CANVAS, ResampleDecision.AUTO_CORRECT)
    assert plan.scale == (1.0, 1.0)


def test_vector_pdf_bigger_oversize_is_cropped_per_edge_not_shrunk() -> None:
    # 100x57.4 → 94x54: 3 мм с края — автоматическая обрезка, макет не ужимается.
    plan = _pdf_plan((100.0, 54.0 * 100.0 / 94.0))
    assert plan.method == METHOD_CANVAS
    assert plan.decision == ResampleDecision.AUTO_CORRECT
    assert plan.scale == (1.0, 1.0)


def test_vector_pdf_twice_the_format_is_rejected() -> None:
    # Ровно вдвое больше: другой формат, отказ (обрезать нечего, масштабировать нельзя).
    plan = _pdf_plan((188.0, 108.0))
    assert plan.decision == ResampleDecision.REJECT
    assert _pdf_plan((188.5, 108.5)).decision == ResampleDecision.REJECT


def test_pdf_low_dpi_page_rescued_by_shrink_is_automatic() -> None:
    plan = _pdf_plan((188.0, 108.0), dpi=150.0)
    assert (plan.method, plan.decision) == (METHOD_SHRINK, ResampleDecision.AUTO_CORRECT)


def test_pdf_is_never_stretched() -> None:
    # 89x51 и 95x55 раньше вытягивались (0.25%, 0.78%): теперь холст без масштаба.
    for actual in ((89.0, 51.0), (95.0, 55.0), (96.0, 56.0), (100.0, 57.6)):
        plan = _pdf_plan(actual)
        assert plan.method == METHOD_CANVAS and plan.scale == (1.0, 1.0), actual
        assert plan.decision == ResampleDecision.AUTO_CORRECT, actual


def test_reveal_comes_first() -> None:
    plan = _pdf_plan((90.0, 50.0), hidden=[(2.0, 2.0)])
    assert (plan.method, plan.decision) == (METHOD_REVEAL, ResampleDecision.AUTO_CORRECT)


def test_order_26306196_page_without_bleed_is_never_stretched() -> None:
    # Файл ровно в формат (630×434) без вылетов, нужно 634×438. Раньше — вытягивание
    # 100.6% × 100.9%. Если Callas-вылеты не подошли, остаётся белое поле 2 мм, масштаб 1.0.
    plan = _pdf_plan((630.0, 434.0), expected=(634.0, 438.0))
    assert plan.method == METHOD_CANVAS and plan.decision == ResampleDecision.AUTO_CORRECT
    assert plan.scale == (1.0, 1.0) and plan.distortion_pct == 0.0
    assert plan.enlarge_mm == pytest.approx((2.0, 2.0))
    config = build_resize_quickfix({1: plan, 2: plan}, 2.0)
    assert [fix["quickfix"] for fix in config["quickfixes"]] == ["set_page_box", "set_page_box"]
    media = config["quickfixes"][0]["instructions"][0]
    assert (media["which_box"], media["left"], media["bottom"], media["right"], media["top"]) == (
        "MediaBox", 2.0, 2.0, 2.0, 2.0,
    )


def test_smaller_page_gets_white_margins_not_enlarged() -> None:
    plan = _pdf_plan((89.0, 52.0))
    assert plan.method == METHOD_CANVAS and plan.scale == (1.0, 1.0)
    assert plan.enlarge_mm == pytest.approx((2.5, 1.0))  # белое поле с каждой стороны


def test_side_equal_to_format_within_noise_is_not_a_shrink() -> None:
    # 605 × 400.00001 → 600 × 400: обрезка 2.5 мм с края, а не уменьшение на 5 мм.
    assert analyze_resample((94.00001, 56.0), TARGET, (300.0, 300.0)).decision == (
        ResampleDecision.AUTO_CORRECT
    )
    plan = _pdf_plan((605.0, 400.00001), expected=(600.0, 400.0))
    assert (plan.method, plan.decision) == (METHOD_CANVAS, ResampleDecision.AUTO_CORRECT)


def test_rescue_and_canvas_quickfix_use_own_instructions_and_fit_variable_limit() -> None:
    rescue = _pdf_plan((188.0, 108.0), dpi=150.0)
    canvas = _pdf_plan((89.0, 51.0))
    config = build_resize_quickfix({1: rescue, 2: canvas}, 2.0)
    kinds = [fix["quickfix"] for fix in config["quickfixes"]]
    assert kinds == ["scale_pages", "set_page_box", "set_page_box"]
    modes = [i["page_scale_mode"] for i in config["quickfixes"][0]["instructions"]]
    assert modes == ["fit_from_outside_cut_page"]
    assert len(quickfix_variable(config)) <= MAX_VARIABLE_LENGTH


# --- пометка size_fix: растр ---------------------------------------------------

def _raster(actual, dpi=300.0, product=(90.0, 50.0)) -> FileCheck:
    check = FileCheck(path=Path("1_2_90x50_4-0_face.tif"))
    check.parsed = SimpleNamespace(
        width_mm=product[0], height_mm=product[1], front_colors=4, back_colors=0, side="face",
    )
    check.actual_width_mm, check.actual_height_mm = actual
    check.width_px = round(actual[0] / 25.4 * dpi)
    check.height_px = round(actual[1] / 25.4 * dpi)
    check.dpi = check.dpi_x = check.dpi_y = dpi
    check.colorspace = "CMYK"
    return check


def _processor(**kwargs) -> BatchProcessor:
    return BatchProcessor(Path("input"), Path("output"), **kwargs)


def test_raster_auto_crop_sets_size_fix_instead_of_warning() -> None:
    check = _raster((96.0, 56.0))
    _processor()._validate_file(check)

    assert check.needs_resample and check.resample_decision == "auto_correct"
    assert check.canvas_correction and check.resample_scale == 1.0
    assert check.size_fix == {
        "method": "canvas", "auto": True, "from_mm": [96.0, 56.0], "to_mm": [94.0, 54.0],
        "detail": check.size_fix["detail"],
    }
    assert "обрезка" in check.size_fix["detail"] and "уменьшение" not in check.size_fix["detail"]
    assert not any("скорректирован" in warning for warning in check.warnings)


def test_raster_smaller_than_format_gets_white_margins_not_enlarged() -> None:
    check = _raster((92.0, 52.0))
    _processor()._validate_file(check)
    assert check.canvas_correction and check.resample_scale == 1.0
    assert check.size_fix["method"] == "canvas" and check.size_fix["auto"] is True
    assert "белые поля" in check.size_fix["detail"] and "увеличение" not in check.size_fix["detail"]


def test_low_resolution_raster_bigger_than_format_is_shrunk_to_reach_min_dpi() -> None:
    # Макет 188x108 мм при 150 DPI — тот же 94x54 при 300 DPI: масштаб поднимает разрешение.
    check = _raster((188.0, 108.0), dpi=150.0)
    _processor()._validate_file(check)
    assert check.resample_decision == "auto_correct" and not check.canvas_correction
    assert check.resample_scale < 1.0
    assert check.size_fix["method"] == "shrink" and "уменьшение" in check.size_fix["detail"]


def test_normal_resolution_raster_twice_the_format_is_rejected_not_shrunk() -> None:
    check = _raster((188.0, 108.0), dpi=300.0)
    _processor()._validate_file(check)
    assert check.resample_decision == "reject" and not check.needs_resample


def test_raster_big_crop_asks_and_confirmation_marks_size_fix() -> None:
    check = _raster((103.0, 63.0))
    _processor()._validate_file(check)

    assert check.resample_decision == "ask_confirmation"
    assert check.size_fix is None
    assert any("требуется подтверждение коррекции" in warning for warning in check.warnings)

    BatchProcessor.confirm_resample(check, True)
    assert check.needs_resample
    assert check.size_fix["method"] == "canvas" and check.size_fix["auto"] is False
    assert "подтверждено оператором" in check.size_fix["detail"]
    assert not any("подтверждена" in warning for warning in check.warnings)


def test_raster_far_bigger_than_format_is_an_error_not_a_confirmation() -> None:
    # A3 вместо A4 (комплект 26296412): ошибка файла → красный заказ с диагностическим PDF.
    check = _raster((297.0, 420.0), product=(297.0, 210.0))
    _processor()._validate_file(check)

    assert check.resample_decision == "reject"
    assert not check.needs_resample and check.size_fix is None
    assert not any("требуется подтверждение" in warning for warning in check.warnings)
    assert any(
        error.startswith("размер 297.0x420.0 мм; ожидается") and "пришлите макет нужного размера" in error
        for error in check.errors
    )


def test_raster_rejected_confirmation_leaves_no_mark() -> None:
    check = _raster((103.0, 63.0))
    _processor()._validate_file(check)
    BatchProcessor.confirm_resample(check, False)
    assert check.size_fix is None
    assert check.resample_decision == "reject" and check.errors


def test_crop_up_to_four_mm_per_edge_is_automatic() -> None:
    check = _raster((98.0, 58.0))  # 2 мм с края
    _processor()._validate_file(check)
    assert check.resample_decision == "auto_correct" and check.size_fix["auto"] is True
    assert check.size_fix["method"] == "canvas"


def test_ask_policy_demotes_auto_correction_without_mark() -> None:
    check = _raster((96.0, 56.0))
    _processor(correction_policy="ask")._validate_file(check)
    assert check.resample_decision == "ask_confirmation" and check.size_fix is None


def test_size_fix_survives_dto_as_json() -> None:
    check = _raster((96.0, 56.0))
    _processor()._validate_file(check)
    check.parsed = None  # DTO ждёт ParsedFilename; для пометки размер имени не нужен
    dto = file_check_to_dto(check)
    assert json.loads(json.dumps(dto))["size_fix"] == check.size_fix
    plain = _raster((94.0, 54.0))
    plain.parsed = None
    assert file_check_to_dto(plain)["size_fix"] is None


def test_make_size_fix_validates_method() -> None:
    fix = make_size_fix("bleed", True, (90.0, 50.0), (94.0, 54.0), "дорисованы вылеты")
    assert fix == {
        "method": "bleed", "auto": True, "from_mm": [90.0, 50.0], "to_mm": [94.0, 54.0],
        "detail": "дорисованы вылеты",
    }
    with pytest.raises(ValueError):
        make_size_fix("squash", True, (1, 1), (1, 1), "")


# --- пометка size_fix: PDF -----------------------------------------------------

def _make_pdf(path: Path, sizes) -> None:
    document = pymupdf.open()
    for width, height in sizes:
        document.new_page(width=width * PT, height=height * PT)
    document.save(str(path))
    document.close()


def _fake_resizer(source, target, page_plans, bleed_mm, label):  # pragma: no cover - not called
    raise AssertionError("resize is not expected during inspection")


def test_pdf_large_format_small_oversize_is_cropped_not_stretched(tmp_path: Path) -> None:
    pdf = tmp_path / "job_(596x396)_4-0_(1-100)_input.pdf"
    _make_pdf(pdf, [(605.0, 400.0)])

    item = BatchProcessor(tmp_path, tmp_path / "out", pdf_resizer=_fake_resizer).inspect_orders()[0].files[0]

    assert item.resample_decision == "auto_correct", (item.errors, item.warnings, item.resample_reason)
    assert item.size_fix["method"] == "canvas" and item.size_fix["auto"] is True
    assert item.size_fix["from_mm"] == [605.0, 400.0] and item.size_fix["to_mm"] == [600.0, 400.0]
    assert "обрезка" in item.size_fix["detail"] and "вытягивание" not in item.size_fix["detail"]
    assert not any("скорректирован" in warning for warning in item.warnings)


def test_pdf_big_crop_asks_then_confirmation_marks_size_fix(tmp_path: Path) -> None:
    pdf = tmp_path / "job_(90x50)_4-4_(1-100).pdf"
    _make_pdf(pdf, [(104.0, 64.0), (104.0, 64.0)])

    item = BatchProcessor(tmp_path, tmp_path / "out", pdf_resizer=_fake_resizer).inspect_orders()[0].files[0]

    assert item.resample_decision == "ask_confirmation"
    assert item.size_fix is None
    assert any(w.startswith("PDF: требуется подтверждение коррекции") for w in item.warnings)

    BatchProcessor.confirm_resample(item, True)
    assert item.size_fix["method"] == "canvas" and item.size_fix["auto"] is False
    assert item.size_fix["from_mm"] == [104.0, 64.0] and item.size_fix["to_mm"] == [94.0, 54.0]
    assert "стр. 1" in item.size_fix["detail"] and "стр. 2" in item.size_fix["detail"]
