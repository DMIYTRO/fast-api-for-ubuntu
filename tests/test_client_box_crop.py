"""Без масштабирования: обрезка до рамки клиента и запрет масштабирующего фикса Callas.

Заказ 26339519 (2026-12-07): (SRA3)-PDF с MediaBox 320×450 мм и CropBox = TrimBox = BleedBox
314×434 мм (рамка изделия по центру). Наша проверка предлагала обрезку 3/8 мм с подтверждением,
а принятая «Коррекция размера макета» Callas уменьшила макет до 99.4 %. Теперь страница
обрезается до рамки клиента автоматически, а фикс, изменивший масштаб, принять нельзя.
"""

from __future__ import annotations

import math
from pathlib import Path

import pymupdf
import pytest

from core.pdf_inspector import inspect_pdf
from processing.batch_processor import BatchProcessor
from processing.pdf_resize_policy import (
    PdfResizeLimits,
    box_insets_mm,
    build_resize_quickfix,
    plan_pdf_page_resize,
)
from processing.resample_policy import METHOD_CANVAS, ResampleDecision
from services.callas_bleed import SCALED_FIX_MESSAGE, scaling_reasons
from services.callas_fix import CallasFixError, CallasFixService, comparison_payload
from tests.test_callas_fix_service import FakeClient, make_pdf

PT = 72.0 / 25.4
LIMITS = PdfResizeLimits(min_dpi=250.0, metadata_tolerance_mm=0.9, auto_mm=4.0, confirm_mm=10.0)


def _pdf(path: Path, size_mm, boxes_mm: dict[str, tuple[float, float, float, float]], origin=(0.0, 0.0)):
    """PDF с MediaBox ``size_mm`` (начало ``origin``, пт) и боксами по отступам (left, bottom, right, top), мм."""
    document = pymupdf.open()
    page = document.new_page(width=size_mm[0] * PT, height=size_mm[1] * PT)
    x0, y0 = origin
    x1, y1 = x0 + size_mm[0] * PT, y0 + size_mm[1] * PT
    document.xref_set_key(page.xref, "MediaBox", f"[{x0} {y0} {x1} {y1}]")
    for name, (left, bottom, right, top) in boxes_mm.items():
        document.xref_set_key(
            page.xref, name,
            f"[{x0 + left * PT} {y0 + bottom * PT} {x1 - right * PT} {y1 - top * PT}]",
        )
    document.save(str(path))
    document.close()
    return inspect_pdf(path).pages[0]


def _plan(page, expected, *, no_scale=False, bleed=2.0):
    return plan_pdf_page_resize(
        (page.width_mm, page.height_mm), expected, math.inf, LIMITS,
        no_scale=no_scale, client_boxes=BatchProcessor._client_boxes(page), bleed_mm=bleed,
    )


def test_box_insets_follow_pdf_edges_even_with_shifted_mediabox(tmp_path):
    insets = (10.0, 4.0, 2.0, 12.0)
    for origin in ((0.0, 0.0), (100.0, 200.0)):
        page = _pdf(tmp_path / f"p{origin[0]}.pdf", (120.0, 180.0), {"TrimBox": insets}, origin)
        got = box_insets_mm(page.mediabox, page.trimbox)
        assert got == pytest.approx(insets, abs=0.01), origin


def test_order_26339519_is_cropped_to_client_box_automatically(tmp_path):
    centred = (3.0, 8.0, 3.0, 8.0)
    page = _pdf(
        tmp_path / "sra3.pdf", (320.0, 450.0),
        {"CropBox": centred, "TrimBox": centred, "BleedBox": centred},
    )
    plan = _plan(page, (314.0, 434.0), no_scale=True)
    assert plan.decision == ResampleDecision.AUTO_CORRECT  # раньше — подтверждение (8 мм > 4)
    assert plan.method == METHOD_CANVAS and plan.scale == (1.0, 1.0)
    assert plan.edges_mm == pytest.approx((-3.0, -8.0, -3.0, -8.0), abs=0.01)
    assert plan.client_box == "BleedBox"
    media = build_resize_quickfix({1: plan}, 2.0)["quickfixes"][0]
    assert media["quickfix"] == "set_page_box"
    instruction = media["instructions"][0]
    assert (instruction["which_box"], instruction["left"], instruction["top"]) == ("MediaBox", -3.0, -8.0)


def test_asymmetric_trimbox_is_cut_exactly_not_by_centre(tmp_path):
    page = _pdf(tmp_path / "a.pdf", (120.0, 180.0), {"TrimBox": (10.0, 4.0, 2.0, 12.0)})
    plan = _plan(page, (108.0, 164.0), bleed=0.0)
    assert plan.decision == ResampleDecision.AUTO_CORRECT
    assert plan.edges_mm == pytest.approx((-10.0, -4.0, -2.0, -12.0), abs=0.01)
    instruction = build_resize_quickfix({1: plan}, 2.0)["quickfixes"][0]["instructions"][0]
    assert (instruction["left"], instruction["bottom"], instruction["right"], instruction["top"]) == (
        pytest.approx(-10.0, abs=0.01), pytest.approx(-4.0, abs=0.01),
        pytest.approx(-2.0, abs=0.01), pytest.approx(-12.0, abs=0.01),
    )


def test_trimbox_of_the_format_keeps_bleed_from_mediabox(tmp_path):
    # Визитка 90×50 с вылетом 2 мм, страница с полями под метки 110×70: обрезка до 94×54.
    page = _pdf(tmp_path / "card.pdf", (110.0, 70.0), {"TrimBox": (10.0, 10.0, 10.0, 10.0)})
    plan = _plan(page, (94.0, 54.0))
    assert plan.decision == ResampleDecision.AUTO_CORRECT
    assert plan.client_box == "TrimBox + вылеты"
    assert plan.edges_mm == pytest.approx((-8.0, -8.0, -8.0, -8.0), abs=0.01)


def test_box_within_noise_is_cropped_to_exact_target(tmp_path):
    page = _pdf(tmp_path / "n.pdf", (120.0, 80.0), {"TrimBox": (10.0, 10.0, 10.0, 10.2)})
    plan = _plan(page, (100.0, 60.0), bleed=0.0)
    left, bottom, right, top = plan.edges_mm
    assert 120.0 + left + right == pytest.approx(100.0, abs=0.01)
    assert 80.0 + bottom + top == pytest.approx(60.0, abs=0.01)


def test_box_of_another_size_or_page_in_format_is_ignored(tmp_path):
    wrong = _pdf(tmp_path / "w.pdf", (120.0, 80.0), {"TrimBox": (20.0, 20.0, 20.0, 20.0)})
    plan = _plan(wrong, (100.0, 60.0), bleed=0.0)
    assert plan.edges_mm is None and plan.decision == ResampleDecision.ASK_CONFIRMATION
    in_format = _pdf(tmp_path / "f.pdf", (94.5, 54.0), {"TrimBox": (2.0, 2.0, 2.5, 2.0)})
    assert _plan(in_format, (94.0, 54.0)).decision == ResampleDecision.ACCEPT


# --- Callas: масштабирующий фикс не принимается ---------------------------------------


def test_scaling_reasons_only_for_size_correction():
    scaled = {"plan_key": "size_correction", "scale_x": 0.994, "scale_y": 0.994}
    assert scaling_reasons(scaled) == ["макет масштабирован (99.4 %)"]
    assert scaling_reasons({"summary": scaled}) == ["макет масштабирован (99.4 %)"]
    assert scaling_reasons({**scaled, "scale_x": 1.0, "scale_y": 1.001}) == []
    assert scaling_reasons({**scaled, "plan_key": "fonts_to_outlines"}) == []
    assert scaling_reasons({"plan_key": "size_correction", "distortion": True}) == ["пропорции макета искажены"]


def test_scaled_size_correction_cannot_be_accepted(tmp_path):
    pdf_dir = tmp_path / "PDF"
    pdf_dir.mkdir()
    source = make_pdf(pdf_dir / "order.pdf", 104, 204)
    fixed = make_pdf(tmp_path / "fixed_source.pdf", 103, 214, scale_y=1.05)
    service = CallasFixService(FakeClient(tmp_path / "jobs", fixed))
    service.start(source, "size_correction")
    state = service.execute(source, "size_correction")
    assert state["status"] == "ready" and scaling_reasons(state)

    payload = comparison_payload(state, "/base", source_only=True, can_accept=True)
    assert payload["can_accept"] is False
    assert payload["accept_blocked"] == SCALED_FIX_MESSAGE

    with pytest.raises(CallasFixError) as refused:
        service.decide(source, "accept")
    assert (refused.value.status_code, refused.value.code) == (409, "callas_fix_scaled")
    assert service.decide(source, "reject")["status"] == "rejected"


_CUT = (3, 8, 3, 8)


@pytest.mark.parametrize("marked, boxes, flagged", [
    # 26383176: все рамки согласны с заказанным размером — лист больше формата не ошибка.
    (True, {"CropBox": _CUT, "BleedBox": _CUT, "TrimBox": _CUT}, False),
    (True, {"BleedBox": _CUT}, False),
    (True, {"BleedBox": _CUT, "TrimBox": (5, 10, 5, 10)}, False),  # TrimBox внутри на вылет
    (True, {"BleedBox": _CUT, "CropBox": (1, 1, 1, 1)}, True),
    (True, {"BleedBox": _CUT, "TrimBox": (20, 20, 20, 20)}, True),
    (True, {"BleedBox": _CUT, "CropBox": (6, 8, 0, 8)}, True),  # тот же размер, сдвинут
    (False, {"BleedBox": _CUT, "CropBox": (1, 1, 1, 1)}, False),
])
def test_client_box_crop_is_flagged_only_when_boxes_conflict(tmp_path, marked, boxes, flagged):
    from services.batch_adapter import OrderArtifacts, completed_order_status
    from services.coordinator import _inspection_status
    from services.dto import order_check_to_dto
    from services.pdf_routing import folder_for_status

    label = "(SRA3)_(434x314)" if marked else "(430x310)"
    source = tmp_path / f"15_KS(K)_{label}_1-0_L10_T1_(19554-26383176)_1.pdf"
    _pdf(source, (320, 450), boxes)
    processor = BatchProcessor(tmp_path, tmp_path / "PDF", pdf_resizer=lambda *args: None)
    order = processor.inspect_order_files([source])
    assert order.passed  # PDF можно собрать
    assert order.files[0].needs_resample
    status = completed_order_status(order, OrderArtifacts(pdf_kind="production"))
    dto = order_check_to_dto(order)
    if flagged:
        assert status == dto["status"] == _inspection_status(order) == "error"
        assert folder_for_status(status) == "Failed"
        assert "320.0x450.0 → 314.0x434.0" in dto["errors"][0]
        assert "BleedBox" in dto["errors"][0]
    else:
        assert status != "error"
        assert not dto["errors"]
