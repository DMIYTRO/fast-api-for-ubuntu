from __future__ import annotations

import json
import math
from pathlib import Path
from types import SimpleNamespace

import pymupdf
import pytest

from processing.batch_processor import BatchProcessor
from processing.pdf_resize_policy import (
    MAX_VARIABLE_LENGTH,
    METHOD_CANVAS,
    METHOD_REVEAL,
    METHOD_SHRINK,
    PdfPagePlan,
    PdfResizeLimits,
    build_resize_quickfix,
    page_min_dpi,
    plan_pdf_page_resize,
    quickfix_variable,
)
from processing.resample_policy import ResampleDecision
from services.callas.page_resize import CallasPdfResizer, PdfResizeError, axis_tolerances, verify_resized_pdf

PT = 72 / 25.4


def _make_pdf(path: Path, sizes: list[tuple[float, float]], bleed_mm: float | None = None) -> None:
    document = pymupdf.open()
    for width, height in sizes:
        page = document.new_page(width=width * PT, height=height * PT)
        if bleed_mm is not None:
            b = bleed_mm * PT
            page.set_trimbox(pymupdf.Rect(b, b, width * PT - b, height * PT - b))
    document.save(str(path))
    document.close()


LIMITS = PdfResizeLimits(
    min_dpi=250, metadata_tolerance_mm=0.1, auto_mm=4.0, confirm_mm=10.0,
    stretch_auto_pct=1.0, stretch_confirm_pct=3.0,
)


def _plan(actual, expected=(94.0, 54.0), dpi=math.inf, hidden=(), limits=LIMITS):
    return plan_pdf_page_resize(actual, expected, dpi, limits, hidden)


def _fill(target=(94.0, 54.0)):
    """Страница на 2 мм больше формата: без масштаба, обрезка по центру (``canvas``)."""
    return _plan((96.0, 56.0), expected=target)


def _rescue():
    """Макет 640×430 с низким разрешением для формата 604×404: единственный масштаб."""
    return _plan((640.0, 430.0), expected=(604.0, 404.0), dpi=240.0)


# --- политика ---------------------------------------------------------------

def test_small_oversize_is_cropped_not_scaled() -> None:
    # Больше формата на 2 мм: обрезка по центру, масштаб 1.0, макет не ужимается.
    plan = _plan((96.0, 56.0))
    assert plan.decision == ResampleDecision.AUTO_CORRECT
    assert plan.method == METHOD_CANVAS
    assert plan.target_mm == (94.0, 54.0)
    assert plan.scale == (1.0, 1.0)
    assert plan.enlarge_mm == pytest.approx((-1.0, -1.0))
    assert plan.crop_mm == pytest.approx((2.0, 2.0))


def test_portrait_page_keeps_its_orientation() -> None:
    plan = _plan((56.0, 96.0))
    assert plan.decision == ResampleDecision.AUTO_CORRECT
    assert plan.target_mm == (54.0, 94.0)


def test_canvas_limits_are_per_edge() -> None:
    # 4 мм с края автоматически (8 мм в сумме), до 8 мм с подтверждением, дальше отказ.
    assert _plan((94.0, 62.0)).decision == ResampleDecision.AUTO_CORRECT
    assert _plan((94.0, 64.0)).decision == ResampleDecision.ASK_CONFIRMATION
    assert _plan((94.0, 80.0)).decision == ResampleDecision.REJECT


def test_hidden_bleed_is_revealed_without_scaling() -> None:
    plan = _plan((90.0, 50.0), hidden=[(2.0, 2.0)])
    assert plan.method == METHOD_REVEAL
    assert plan.decision == ResampleDecision.AUTO_CORRECT
    assert plan.scale == (1.0, 1.0)
    assert plan.enlarge_mm == (2.0, 2.0)


def test_too_little_hidden_content_falls_back_to_white_margins() -> None:
    plan = _plan((90.0, 50.0), hidden=[(2.0, 1.0)])
    assert plan.method == METHOD_CANVAS
    assert plan.scale == (1.0, 1.0)
    assert plan.enlarge_mm == (2.0, 2.0)  # белое поле 2 мм с каждой стороны


def test_reveal_is_not_used_when_page_is_larger_on_one_side() -> None:
    plan = _plan((95.0, 50.0), hidden=[(5.0, 5.0)])
    assert plan.method == METHOD_CANVAS and plan.scale == (1.0, 1.0)


def test_reveal_beats_white_margins_for_a_bigger_gap() -> None:
    # Скрытый вылет 3 мм: 6 мм прироста — на край 3 мм, автоматически и без белого поля.
    plan = _plan((88.0, 48.0), hidden=[(3.0, 3.0)])
    assert plan.method == METHOD_REVEAL and plan.decision == ResampleDecision.AUTO_CORRECT


def test_page_is_never_stretched_or_enlarged_by_scale() -> None:
    # Прежнее вытягивание (0.25%…1.7%) и пропорциональное увеличение: теперь холст.
    for actual, expected in (
        ((89.0, 51.0), (94.0, 54.0)),
        ((89.0, 52.0), (94.0, 54.0)),
        ((605.0, 400.0), (600.0, 400.0)),
        ((610.0, 400.0), (600.0, 400.0)),
        ((595.0, 400.0), (600.0, 400.0)),
    ):
        plan = _plan(actual, expected=expected)
        assert plan.method == METHOD_CANVAS, (actual, plan.method)
        assert plan.scale == (1.0, 1.0)
        assert plan.distortion_pct == 0.0


def test_large_format_small_oversize_is_automatic_crop() -> None:
    # 605x400 → 600x400: 2.5 мм с края — автоматическая обрезка без искажения.
    plan = _plan((605.0, 400.0), expected=(600.0, 400.0))
    assert plan.method == METHOD_CANVAS
    assert plan.decision == ResampleDecision.AUTO_CORRECT
    assert plan.enlarge_mm == pytest.approx((-2.5, 0.0))


def test_bigger_oversize_asks_and_huge_is_rejected() -> None:
    # 610x400: 5 мм с края — подтверждение; 630x400: 15 мм с края — отказ.
    assert _plan((610.0, 400.0), expected=(600.0, 400.0)).decision == ResampleDecision.ASK_CONFIRMATION
    assert _plan((630.0, 400.0), expected=(600.0, 400.0)).decision == ResampleDecision.REJECT


def test_low_resolution_oversize_is_not_scaled() -> None:
    # С 2026-12-07 масштаба нет и ради низкого разрешения (заказ 26339519): 240 dpi при
    # уменьшении до формата дали бы 254 dpi, но страница только обрезается, а 18 мм с края
    # больше предела — отказ «пришлите макет нужного размера».
    plan = _rescue()
    assert plan.method == METHOD_CANVAS
    assert plan.scale == (1.0, 1.0)
    assert plan.decision == ResampleDecision.REJECT


def test_scaling_is_not_used_when_it_does_not_reach_min_dpi_or_page_is_vector() -> None:
    # 200 dpi → 212 dpi после уменьшения: до нормы не дотягивает, масштаб не нужен.
    assert _plan((640.0, 430.0), expected=(604.0, 404.0), dpi=200.0).method == METHOD_CANVAS
    # Векторная страница (dpi = inf): только обрезка.
    assert _plan((640.0, 430.0), expected=(604.0, 404.0)).method == METHOD_CANVAS
    # Нормальное разрешение: обрезка, макет не ужимается.
    assert _plan((640.0, 430.0), expected=(604.0, 404.0), dpi=300.0).method == METHOD_CANVAS


def test_low_resolution_rescue_still_rejects_a_different_format() -> None:
    # Правило «другой формат» (уменьшение больше 10%) не отменяется низким разрешением,
    # если после масштаба разрешение всё равно ниже нормы.
    plan = _plan((297.0, 420.0), expected=(214.0, 301.0), dpi=150.0)
    assert plan.method == METHOD_CANVAS
    assert plan.decision == ResampleDecision.REJECT


def test_page_min_dpi_ignores_missing_values_and_vector_pages() -> None:
    images = [SimpleNamespace(effective_dpi_x=320.0, effective_dpi_y=None),
              SimpleNamespace(effective_dpi_x=300.0, effective_dpi_y=310.0)]
    assert page_min_dpi(images) == 300.0
    assert page_min_dpi([]) == math.inf


# --- QuickFix JSON ----------------------------------------------------------

def test_canvas_quickfix_moves_mediabox_and_sets_boxes_from_it() -> None:
    config = build_resize_quickfix({1: _fill(), 2: _fill()}, 2.0)
    canvas, boxes = config["quickfixes"]
    assert canvas["quickfix"] == "set_page_box"
    assert [(i["which_box"], i["page_selector"], i["left"], i["top"]) for i in canvas["instructions"]] == [
        ("MediaBox", "all", -1.0, -1.0),
    ]
    assert boxes["quickfix"] == "set_page_box"
    assert [(b["which_box"], b["from_box_or_absolute"], b["left"]) for b in boxes["instructions"]] == [
        ("CropBox", "MediaBox", 0), ("BleedBox", "MediaBox", 0), ("TrimBox", "MediaBox", -2.0),
    ]


def test_no_plan_produces_scale_pages() -> None:
    plans = {1: _rescue(), 2: _fill(), 3: _plan((600.0, 400.0), expected=(604.0, 404.0), hidden=[(2.0, 2.0)])}
    for plan in plans.values():
        assert plan.scale == (1.0, 1.0)
    config = build_resize_quickfix({1: _fill(), 2: _fill()}, 2.0)
    assert "scale_pages" not in [fix["quickfix"] for fix in config["quickfixes"]]


def test_mixed_orientation_uses_same_config_and_fits_variable_limit() -> None:
    landscape = build_resize_quickfix({1: _fill()}, 2.0)
    mixed = build_resize_quickfix({1: _fill(), 2: _plan((56.0, 96.0))}, 2.0)
    assert mixed == landscape
    value = quickfix_variable(mixed)
    assert "\n" not in value
    assert json.loads(value) == mixed


def test_methods_per_page_get_own_selectors_and_fit_variable_limit() -> None:
    reveal = _plan((600.0, 400.0), expected=(604.0, 404.0), hidden=[(2.0, 2.0)])
    crop = _plan((608.0, 408.0), expected=(604.0, 404.0))
    assert (reveal.method, crop.method) == (METHOD_REVEAL, METHOD_CANVAS)
    config = build_resize_quickfix({1: reveal, 2: crop}, 2.0)
    kinds = [fix["quickfix"] for fix in config["quickfixes"]]
    assert kinds == ["enlarge_pages", "set_page_box", "set_page_box"]
    enlarge = config["quickfixes"][0]["instructions"]
    assert [(i["page_selector"], i["which_edges"], i["enlarge_by"]) for i in enlarge] == [
        ("1", "left_and_right", 2.0), ("1", "top_and_bottom", 2.0),
    ]
    canvas = config["quickfixes"][1]["instructions"]
    assert [(i["page_selector"], i["left"], i["top"]) for i in canvas] == [("2", -2.0, -2.0)]
    # Худший реальный случай (PDF заказа — не больше двух страниц): разные способы и
    # раздвигание по обеим осям на разную величину укладываются в лимит переменной.
    worst = build_resize_quickfix(
        {
            1: _plan((600.4, 400.6), expected=(604.0, 404.0), hidden=[(2.0, 2.0)]),
            2: _plan((607.3, 409.1), expected=(604.0, 404.0)),
        },
        2.0,
    )
    assert len(quickfix_variable(worst)) <= MAX_VARIABLE_LENGTH


def test_quickfix_variable_rejects_too_long_json() -> None:
    with pytest.raises(ValueError, match="лимита"):
        quickfix_variable({"x": "a" * MAX_VARIABLE_LENGTH})


def test_pages_with_different_formats_are_refused() -> None:
    with pytest.raises(ValueError):
        build_resize_quickfix({1: _fill(), 2: _fill((100.0, 60.0))}, 2.0)


# --- исполнитель callas -----------------------------------------------------

class _FakeClient:
    def __init__(self, result_pdf: Path) -> None:
        self.result_pdf = result_pdf
        self.calls: list[dict] = []
        self.deleted: list[str] = []

    def process(self, pdf, profile, mode, **kwargs):
        self.calls.append({"pdf": pdf, "profile": profile, "mode": mode, **kwargs})
        return SimpleNamespace(output_pdf=self.result_pdf, summary={})

    def delete(self, job_id):
        self.deleted.append(job_id)

    def job_dir(self, job_id):
        return self.result_pdf.parent / "no-such-job-dir"


def test_resizer_passes_quickfix_variable_and_publishes_verified_result(tmp_path: Path) -> None:
    source = tmp_path / "in.pdf"
    _make_pdf(source, [(96.0, 56.0)])
    callas_out = tmp_path / "callas.pdf"
    _make_pdf(callas_out, [(94.0, 54.0)], bleed_mm=2.0)
    client = _FakeClient(callas_out)
    target = tmp_path / "out.pdf"

    CallasPdfResizer(client, "Image Magic/Apply QuickFix config")(
        source, target, {1: _fill()}, 2.0, "order"
    )

    call = client.calls[0]
    assert call["profile"] == "Image Magic/Apply QuickFix config"
    assert call["mode"] == "fix"
    config = json.loads(call["variables"]["quickfix_config"])
    assert config["quickfixes"][0]["quickfix"] == "set_page_box"
    assert target.is_file()
    assert client.deleted


def test_resizer_rejects_unchanged_result(tmp_path: Path) -> None:
    # Ошибка в QuickFix JSON: callas возвращает файл без изменений и без ошибки.
    source = tmp_path / "in.pdf"
    _make_pdf(source, [(96.0, 56.0)])
    target = tmp_path / "out.pdf"
    with pytest.raises(PdfResizeError, match="размер страницы"):
        CallasPdfResizer(_FakeClient(source))(source, target, {1: _fill()}, 2.0, "order")
    assert not target.exists()


def test_verify_checks_trimbox_and_page_count(tmp_path: Path) -> None:
    pdf = tmp_path / "r.pdf"
    _make_pdf(pdf, [(94.0, 54.0)])  # TrimBox = MediaBox, без вылетов
    with pytest.raises(PdfResizeError, match="TrimBox"):
        verify_resized_pdf(pdf, {1: (94.0, 54.0)}, 2.0)
    with pytest.raises(PdfResizeError, match="страниц"):
        verify_resized_pdf(pdf, {1: (94.0, 54.0), 2: (94.0, 54.0)}, 2.0)


def _reveal_plan(enlarge=(0.6, 0.0), target=(52.0, 152.0)):
    return PdfPagePlan(
        ResampleDecision.AUTO_CORRECT, "reveal", target, (1.0, 1.0), (0.0, 0.0), enlarge,
        (math.inf, math.inf), "reveal",
    )


def test_reveal_leaves_noise_axis_untouched_and_passes_verification(tmp_path: Path) -> None:
    # Заказ 26170765: страница 50.8×152.4 для формата 52×152 раздвигается по ширине,
    # а 0.4 мм лишней высоты — шум (≤ 0.9 мм), reveal её не трогает.
    source = tmp_path / "in.pdf"
    _make_pdf(source, [(50.8, 152.4)])
    callas_out = tmp_path / "callas.pdf"
    _make_pdf(callas_out, [(52.0, 152.4)], bleed_mm=2.0)
    plan = _reveal_plan()

    with pytest.raises(PdfResizeError, match="152.40"):
        verify_resized_pdf(callas_out, {1: plan.target_mm}, 2.0)  # строгая проверка

    target = tmp_path / "out.pdf"
    CallasPdfResizer(_FakeClient(callas_out))(source, target, {1: plan}, 2.0, "order")
    assert target.is_file()


def test_reveal_still_fails_when_the_growing_axis_is_not_reached(tmp_path: Path) -> None:
    callas_out = tmp_path / "callas.pdf"
    _make_pdf(callas_out, [(50.8, 152.4)], bleed_mm=2.0)  # callas ничего не раздвинул
    plan = _reveal_plan()
    with pytest.raises(PdfResizeError, match="52.00"):
        verify_resized_pdf(callas_out, {1: plan.target_mm}, 2.0, axis_tolerances({1: plan}))


def test_noise_tolerance_is_only_for_reveal_axes_without_growth() -> None:
    reveal = _reveal_plan()
    canvas = _fill()
    tolerances = axis_tolerances({1: reveal, 2: canvas})
    assert tolerances[1][0] < 0.2 < tolerances[1][1]
    assert tolerances[2] == (0.1, 0.1)


# --- BatchProcessor ---------------------------------------------------------

def _fake_resizer(calls: list):
    def resize(source, target, page_plans, bleed_mm, label):
        targets = {n: p.target_mm for n, p in page_plans.items()}
        calls.append((Path(source).name, targets, {n: p.method for n, p in page_plans.items()}, bleed_mm))
        _make_pdf(Path(target), [targets[n] for n in sorted(targets)], bleed_mm=bleed_mm)
        return {}
    return resize


def test_pdf_with_small_size_deviation_is_planned_for_quickfix(tmp_path: Path) -> None:
    pdf = tmp_path / "job_(90x50)_4-0_(1-100)_input.pdf"
    _make_pdf(pdf, [(96.0, 56.0)])

    order = BatchProcessor(tmp_path, tmp_path / "output", pdf_resizer=_fake_resizer([])).inspect_orders()[0]

    item = order.files[0]
    assert order.passed, item.errors
    assert item.needs_resample
    assert item.resample_decision == "auto_correct"
    assert {n: p.target_mm for n, p in item.pdf_resize_plans.items()} == {1: (94.0, 54.0)}
    assert not any("скорректирован" in warning for warning in item.warnings)
    assert item.size_fix == {
        "method": "canvas", "auto": True, "from_mm": [96.0, 56.0], "to_mm": [94.0, 54.0],
        "detail": item.size_fix["detail"],
    }
    assert "обрезка" in item.size_fix["detail"] and "уменьшение" not in item.size_fix["detail"]


def test_pdf_size_error_is_kept_when_quickfix_is_disabled(tmp_path: Path) -> None:
    pdf = tmp_path / "job_(90x50)_4-0_(1-100)_input.pdf"
    _make_pdf(pdf, [(96.0, 56.0)])

    item = BatchProcessor(tmp_path, tmp_path / "output").inspect_orders()[0].files[0]

    assert any("Автоматическая коррекция" in error for error in item.errors)
    assert not item.needs_resample


def test_ask_policy_requires_confirmation_before_pdf_resize(tmp_path: Path) -> None:
    pdf = tmp_path / "job_(90x50)_4-0_(1-100)_input.pdf"
    _make_pdf(pdf, [(96.0, 56.0)])
    processor = BatchProcessor(
        tmp_path, tmp_path / "output", pdf_resizer=_fake_resizer([]), correction_policy="ask"
    )

    item = processor.inspect_orders()[0].files[0]
    assert item.resample_decision == "ask_confirmation"
    assert not item.needs_resample

    assert item.size_fix is None
    assert any("требуется подтверждение коррекции" in warning for warning in item.warnings)

    BatchProcessor.confirm_resample(item, True)
    assert item.needs_resample and item.pdf_resize_plans
    assert item.size_fix["method"] == "canvas" and item.size_fix["auto"] is False
    assert not any("подтверждена" in warning for warning in item.warnings)


def test_prepare_page_pdfs_uses_resized_copy_and_page_refs_expect_target(tmp_path: Path) -> None:
    pdf = tmp_path / "job_(90x50)_4-4_(1-100).pdf"
    _make_pdf(pdf, [(96.0, 56.0), (96.0, 56.0)])
    calls: list = []
    processor = BatchProcessor(tmp_path, tmp_path / "output", pdf_resizer=_fake_resizer(calls))
    order = processor.inspect_orders()[0]
    assert order.passed, order.files[0].errors

    ordered = processor._ordered_files_for_creation(order)
    refs = processor._build_page_refs(ordered)
    work = tmp_path / "work"
    work.mkdir()
    page_pdfs = processor._prepare_page_pdfs(refs, work)

    assert calls == [(pdf.name, {1: (94.0, 54.0), 2: (94.0, 54.0)}, {1: "canvas", 2: "canvas"}, 2.0)]
    assert len(page_pdfs) == 1 and Path(page_pdfs[0]).parent == work
    assert [(r.expected_width_mm, r.expected_height_mm) for r in refs] == [(94.0, 54.0)] * 2
    assert pdf.stat().st_size > 0  # исходник не тронут
    action = order.files[0].processing_actions[-1]
    assert action["method"] == "callas_quickfix"
    assert [page["method"] for page in action["pages"]] == ["canvas", "canvas"]


def test_rotated_pdf_page_is_not_resized(tmp_path: Path) -> None:
    pdf = tmp_path / "job_(90x50)_4-0_(1-100)_input.pdf"
    document = pymupdf.open()
    page = document.new_page(width=96 * PT, height=56 * PT)
    page.set_rotation(90)
    document.save(str(pdf))
    document.close()

    item = BatchProcessor(tmp_path, tmp_path / "output", pdf_resizer=_fake_resizer([])).inspect_orders()[0].files[0]

    assert not item.needs_resample
    assert any("Автоматическая коррекция" in error for error in item.errors)


def test_pdf_with_hidden_bleed_is_planned_as_reveal(tmp_path: Path) -> None:
    pdf = tmp_path / "job_(90x50)_4-0_(1-100)_input.pdf"
    document = pymupdf.open()
    page = document.new_page(width=90 * PT, height=50 * PT)
    page.draw_rect(pymupdf.Rect(-2 * PT, -2 * PT, 92 * PT, 52 * PT), color=None, fill=(0, 0, 1))
    document.save(str(pdf))
    document.close()

    item = BatchProcessor(tmp_path, tmp_path / "output", pdf_resizer=_fake_resizer([])).inspect_orders()[0].files[0]

    assert item.needs_resample, item.errors
    assert item.pdf_resize_plans[1].method == "reveal"
    assert item.size_fix["method"] == "reveal" and item.size_fix["auto"] is True
    assert "скрытые вылеты" in item.size_fix["detail"]
    assert item.warnings == []
