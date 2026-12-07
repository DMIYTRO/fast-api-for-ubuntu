"""Коррекция размера страниц PDF через QuickFix callas pdfToolbox.

Макет никогда не масштабируется: ни растяжения, ни пропорционального уменьшения или
увеличения (с 2026-12-07 убрано и уменьшение ради низкого разрешения, заказ 26339519).
Остаются только обрезка и дорисовка полей. Для каждой страницы выбирается наименее
разрушительный способ (по порядку):

0. ``canvas`` по рамке клиента (``_client_box_plan``): у страницы есть BleedBox / TrimBox /
   CropBox внутри MediaBox (рамка изделия меньше рамки материала) и её размер — ожидаемый
   формат (или TrimBox + 2 вылета) с допуском ``metadata_tolerance_mm``: MediaBox
   обрезается ровно до этой рамки (несимметрично, ``PdfPagePlan.edges_mm``), без масштаба и
   автоматически при любой величине обрезки — клиент сам указал изделие.
1. ``reveal`` — страница меньше формата, а фоновый объект уже заходит за её край:
   страница раздвигается (``enlarge_pages``) и скрытые вылеты становятся видимыми.
   Содержимое не масштабируется, DPI не меняется.
2. ``canvas`` — без масштабирования (``analyze_canvas``): лишнее обрезается по центру,
   недостающее добавляется белым полем сдвигом MediaBox (``set_page_box``, знаковые
   смещения краёв в ``PdfPagePlan.enlarge_mm``). Пределы на один край: до ``auto_crop_mm``
   (4 мм) автоматически, до ``confirm_crop_mm`` (10 мм) с подтверждением оператора, больше —
   отказ. Дорисовка вылетов Callas (``callas_auto_bleed``)
   идёт до этой лестницы, при осмотре файла; сюда файл попадает, если она не подошла.

Растяжение (``stretch``), увеличение (``fill``) и уменьшение (``shrink``) больше не строятся;
константы и ветки QuickFix остались для чтения старых прогонов.

Файлы с меткой «без масштабирования» в имени (``PrePressProfile.no_scale_name_markers``:
``(SRA3P)``, ``(SRA3)``, ``(BAN)``) не проходят лестницу: единственный способ —
``canvas`` (по рамке клиента или по центру); reveal не рассматривается.

Пороги reveal и ``canvas`` одинаковые и считаются на ОДИН край (прирост или обрезка делятся
поровну): ``auto_crop_mm`` / ``confirm_crop_mm`` профиля (4 / 10 мм); у файлов с меткой —
``canvas_auto_edge_mm`` / ``canvas_confirm_edge_mm``.
После любого способа BleedBox = MediaBox, TrimBox — внутрь на вылет, CropBox = MediaBox.
JSON применяет профиль «Image Magic/Apply QuickFix config» из переменной
``quickfix_config`` (``scripts/build_quickfix_profile.py``).
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from config.profiles import DEFAULT_SHRINK_AUTO_MAX_MM, DEFAULT_SHRINK_CONFIRM_MAX_PCT

from .resample_policy import METHOD_CANVAS, ResampleDecision, analyze_canvas

#: Имя переменной профиля, из которой QuickFix читает JSON.
QUICKFIX_VARIABLE = "quickfix_config"
#: Сервис callas принимает значение переменной не длиннее 1024 символов.
MAX_VARIABLE_LENGTH = 1024

METHOD_FILL = "fill"
METHOD_STRETCH = "stretch"
METHOD_REVEAL = "reveal"
#: Пропорциональное уменьшение (масштаб < 1); QuickFix — как у ``fill``.
METHOD_SHRINK = "shrink"
# ``METHOD_CANVAS`` (из ``resample_policy``, общий с растром) — без масштабирования:
# белые поля и/или центральная обрезка сдвигом MediaBox (только файлы с меткой
# «без масштабирования» в имени).
# При равном решении: показать скрытое → уменьшить ради разрешения → холст (обрезка или
# белые поля). ``stretch`` и ``fill`` не строятся, порядок оставлен для старых планов.
_METHOD_ORDER = {
    METHOD_REVEAL: 0, METHOD_SHRINK: 1, METHOD_CANVAS: 2, METHOD_STRETCH: 3, METHOD_FILL: 4,
}

_EPSILON = 0.01
#: Вытягивание с меньшим искажением, %, — это пропорциональный масштаб, не вытягивание.
_MIN_STRETCH_DISTORTION_PCT = 0.01

_DECISION_RANK = {
    ResampleDecision.ACCEPT: 0,
    ResampleDecision.AUTO_CORRECT: 1,
    ResampleDecision.ASK_CONFIRMATION: 2,
    ResampleDecision.REJECT: 3,
}


@dataclass(frozen=True)
class PdfPagePlan:
    """Решение по одной странице PDF."""

    decision: ResampleDecision
    method: str
    #: Формат с вылетами в ориентации страницы.
    target_mm: tuple[float, float]
    #: Масштаб по ширине и высоте (у ``reveal`` и ``canvas`` — 1).
    scale: tuple[float, float]
    #: Обрезка в сумме по ширине и высоте у ``shrink``/``fill``/``canvas``; у остальных — 0.
    crop_mm: tuple[float, float]
    #: Сдвиг краёв MediaBox с каждой стороны (по ширине, по высоте), мм. У ``reveal`` —
    #: прирост страницы (≥ 0). У ``canvas`` — со знаком: положительный — белое поле
    #: наружу, отрицательный — обрезка внутрь (половина разницы ``target - actual``).
    #: У остальных — 0.
    enlarge_mm: tuple[float, float]
    effective_dpi: tuple[float, float]
    reason: str
    #: ``canvas`` по рамке клиента: сдвиг каждого края MediaBox (left, bottom, right, top), мм,
    #: со знаком (+ наружу, − внутрь). ``None`` — края сдвигаются поровну (``enlarge_mm``).
    edges_mm: tuple[float, float, float, float] | None = None
    #: Рамка клиента, по которой обрезана страница (``TrimBox``, ``BleedBox``, ``CropBox``).
    client_box: str = ""

    @property
    def distortion_pct(self) -> float:
        """Искажение пропорций, %: 0 у ``fill``, ``reveal`` и ``canvas``."""
        return abs(self.scale[0] / self.scale[1] - 1.0) * 100.0


@dataclass(frozen=True)
class PdfResizeLimits:
    min_dpi: float
    metadata_tolerance_mm: float
    auto_mm: float
    confirm_mm: float
    stretch_auto_pct: float = 0.0
    stretch_confirm_pct: float = 0.0
    #: Предел автоматического уменьшения, мм (``PrePressProfile.shrink_auto_mm``).
    shrink_auto_mm: float = DEFAULT_SHRINK_AUTO_MAX_MM
    #: Предел уменьшения с подтверждением, % (``PrePressProfile.shrink_confirm_pct``).
    shrink_confirm_pct: float | None = DEFAULT_SHRINK_CONFIRM_MAX_PCT
    #: ``canvas`` (метки без масштабирования): пределы на ОДИН край, мм.
    canvas_auto_edge_mm: float = 4.0
    canvas_confirm_edge_mm: float = 8.0


def page_min_dpi(images: Iterable[Any]) -> float:
    """Наименьший эффективный DPI изображений страницы; без растров — без ограничения."""
    values = [
        float(dpi)
        for image in images
        if getattr(image, "counts_for_resolution", True)
        for dpi in (getattr(image, "effective_dpi_x", None), getattr(image, "effective_dpi_y", None))
        if dpi
    ]
    return min(values) if values else math.inf


def _by_edge(edge_mm: float, limits: PdfResizeLimits) -> ResampleDecision:
    """Решение по изменению на ОДНОМ крае страницы (пределы профиля ``auto_mm``/``confirm_mm``)."""
    if edge_mm <= limits.auto_mm + _EPSILON:
        return ResampleDecision.AUTO_CORRECT
    if edge_mm <= limits.confirm_mm + _EPSILON:
        return ResampleDecision.ASK_CONFIRMATION
    return ResampleDecision.REJECT


def _reveal_plan(actual, target, dpi, hidden, limits) -> PdfPagePlan | None:
    grow = (target[0] - actual[0], target[1] - actual[1])
    if min(grow) < -limits.metadata_tolerance_mm - _EPSILON:
        return None  # страница больше формата хотя бы по одной стороне — раздвигать нечего
    side = (max(grow[0], 0.0) / 2.0, max(grow[1], 0.0) / 2.0)
    if not any(hx + _EPSILON >= side[0] and hy + _EPSILON >= side[1] for hx, hy in hidden):
        return None
    decision = _by_edge(max(side), limits)
    if decision == ResampleDecision.REJECT:
        return None
    return PdfPagePlan(
        decision, METHOD_REVEAL, target, (1.0, 1.0), (0.0, 0.0), side, (dpi, dpi),
        f"скрытые вылеты макета показаны: страница раздвинута на "
        f"{side[0]:.2f}/{side[1]:.2f} мм с каждой стороны без масштабирования",
    )


def _canvas_plan(actual, target, dpi, limits, *, marked: bool = False) -> PdfPagePlan:
    """Холст: файл с меткой — пределы ``canvas_*``, остальные — ``auto_mm``/``confirm_mm`` (на край)."""
    plan = analyze_canvas(
        actual, target, (dpi, dpi),
        min_dpi=limits.min_dpi,
        metadata_tolerance_mm=limits.metadata_tolerance_mm,
        auto_edge_mm=limits.canvas_auto_edge_mm if marked else limits.auto_mm,
        confirm_edge_mm=limits.canvas_confirm_edge_mm if marked else limits.confirm_mm,
    )
    offset = ((target[0] - actual[0]) / 2.0, (target[1] - actual[1]) / 2.0)
    return PdfPagePlan(
        plan.decision, METHOD_CANVAS, target, (1.0, 1.0), plan.crop_mm, offset,
        plan.effective_dpi, plan.reason,
    )


#: Рамки клиента в порядке предпочтения: BleedBox — изделие с вылетами, TrimBox — сам формат
#: (у эталонов с вылетом внутри, (SRA3)/(SRA3P), тоже совпадает с целью), CropBox — видимая
#: область.
CLIENT_BOXES = ("BleedBox", "TrimBox", "CropBox")


def box_insets_mm(
    mediabox: tuple[float, float, float, float],
    box: tuple[float, float, float, float],
) -> tuple[float, float, float, float]:
    """Отступы рамки от краёв MediaBox (left, bottom, right, top), мм; > 0 — рамка внутри.

    Координаты — как их отдаёт PyMuPDF (``PdfPageInfo``): MediaBox — в координатах PDF,
    остальные боксы — x как в PDF, y от ВЕРХНЕГО края MediaBox вниз.
    """
    to_mm = 25.4 / 72.0
    height = mediabox[3] - mediabox[1]
    return (
        (box[0] - mediabox[0]) * to_mm,
        (height - box[3]) * to_mm,
        (mediabox[2] - box[2]) * to_mm,
        box[1] * to_mm,
    )


def _client_box_plan(
    actual: tuple[float, float],
    target: tuple[float, float],
    dpi: float,
    boxes: Mapping[str, tuple[float, float, float, float]],
    bleed_mm: float,
    tolerance_mm: float,
) -> PdfPagePlan | None:
    """Обрезка MediaBox до рамки клиента нужного размера, без масштаба; иначе ``None``.

    ``boxes`` — отступы рамок от MediaBox (``box_insets_mm``). Рамка подходит, если она
    целиком внутри MediaBox, хотя бы с одного края меньше её и её размер равен ``target``
    (TrimBox — также ``target`` минус два вылета: тогда берётся TrimBox с вылетами, если они
    помещаются в MediaBox) с допуском ``tolerance_mm``. Остаток допуска делится поровну на
    два края, так что страница получается ровно ``target``.
    """
    for name in CLIENT_BOXES:
        insets = boxes.get(name)
        if insets is None or min(insets) < -_EPSILON or max(insets) <= _EPSILON:
            continue
        variants = [insets]
        if name == "TrimBox" and bleed_mm > 0:
            grown = tuple(value - bleed_mm for value in insets)
            if min(grown) >= -_EPSILON:
                variants.append(grown)
        for left, bottom, right, top in variants:
            size = (actual[0] - left - right, actual[1] - bottom - top)
            if any(abs(s - t) > tolerance_mm + _EPSILON for s, t in zip(size, target)):
                continue
            half = ((target[0] - size[0]) / 2.0, (target[1] - size[1]) / 2.0)
            edges = (-left + half[0], -bottom + half[1], -right + half[0], -top + half[1])
            edges = tuple(round(value, 3) for value in edges)
            if max(abs(value) for value in edges) <= _EPSILON:
                continue
            label = name if (left, bottom, right, top) == insets else f"{name} + вылеты"
            return PdfPagePlan(
                ResampleDecision.AUTO_CORRECT, METHOD_CANVAS, target, (1.0, 1.0),
                (max(0.0, actual[0] - target[0]), max(0.0, actual[1] - target[1])),
                ((target[0] - actual[0]) / 2.0, (target[1] - actual[1]) / 2.0),
                (dpi, dpi),
                f"обрезка по рамке клиента {label} без масштабирования: "
                f"слева {-edges[0]:.2f}, справа {-edges[2]:.2f}, снизу {-edges[1]:.2f}, "
                f"сверху {-edges[3]:.2f} мм",
                edges_mm=edges,
                client_box=label,
            )
    return None


def plan_pdf_page_resize(
    actual_mm: tuple[float, float],
    expected_mm: tuple[float, float],
    min_page_dpi: float,
    limits: PdfResizeLimits,
    hidden_margins_mm: Iterable[tuple[float, float]] = (),
    no_scale: bool = False,
    client_boxes: Mapping[str, tuple[float, float, float, float]] | None = None,
    bleed_mm: float = 0.0,
) -> PdfPagePlan:
    """Лучший план для страницы среди способов и двух ориентаций целевого формата.

    Если у страницы есть рамка клиента нужного размера (``client_boxes``, отступы от
    MediaBox — ``box_insets_mm``), а сама страница в формат не попадает, — обрезка ровно по
    ней (``_client_box_plan``), и для файлов с меткой «без масштабирования» тоже.
    Иначе сначала — мягчайшее решение (принять → авто → подтверждение → отказ), при равном —
    способ по порядку reveal → canvas, затем меньшее изменение холста. Масштабирования нет.

    50×90 и 90×50 равноправны: страница не поворачивается, ориентация цели берётся
    та, что ближе к странице.

    ``no_scale`` (метка «без масштабирования» в имени файла): единственный способ —
    ``canvas`` (белые поля / центральная обрезка без масштаба); скрытые вылеты и
    вытягивание не рассматриваются. Из двух ориентаций — с мягчайшим решением, затем с
    меньшим изменением холста.
    """
    in_format = any(
        all(abs(a - t) <= limits.metadata_tolerance_mm + _EPSILON for a, t in zip(actual_mm, target))
        for target in (expected_mm, (expected_mm[1], expected_mm[0]))
    )
    if client_boxes and not in_format:
        for target in (expected_mm, (expected_mm[1], expected_mm[0])):
            plan = _client_box_plan(
                actual_mm, target, min_page_dpi, client_boxes, bleed_mm, limits.metadata_tolerance_mm
            )
            if plan is not None:
                return plan
    if no_scale:
        return min(
            (
                _canvas_plan(actual_mm, target, min_page_dpi, limits, marked=True)
                for target in (expected_mm, (expected_mm[1], expected_mm[0]))
            ),
            key=lambda plan: (
                _DECISION_RANK[plan.decision], max(abs(value) for value in plan.enlarge_mm)
            ),
        )
    hidden = tuple(hidden_margins_mm)
    candidates: list[PdfPagePlan] = []
    for target in (expected_mm, (expected_mm[1], expected_mm[0])):
        canvas = _canvas_plan(actual_mm, target, min_page_dpi, limits)
        candidates.append(canvas)
        if canvas.decision == ResampleDecision.ACCEPT:
            continue
        reveal = _reveal_plan(actual_mm, target, min_page_dpi, hidden, limits)
        if reveal is not None:
            candidates.append(reveal)
    return min(
        candidates,
        key=lambda plan: (
            _DECISION_RANK[plan.decision],
            _METHOD_ORDER[plan.method],
            max(abs(value) for value in plan.enlarge_mm),
            max(plan.crop_mm),
        ),
    )


def worst_plan(plans: Iterable[PdfPagePlan]) -> PdfPagePlan:
    """Самое строгое решение среди страниц файла (при равенстве — с большей обрезкой)."""
    return max(plans, key=lambda plan: (_DECISION_RANK[plan.decision], max(plan.crop_mm)))


def _selector(pages: list[int], total: int) -> str:
    return "all" if len(pages) == total else ",".join(str(page) for page in pages)


def _box(which: str, offset_mm: float) -> dict[str, Any]:
    """Бокс от MediaBox со сдвигом всех краёв (отрицательный — внутрь страницы)."""
    return {
        "page_selector": "all",
        "which_box": which,
        "from_box_or_absolute": "MediaBox",
        "left": offset_mm,
        "bottom": offset_mm,
        "right": offset_mm,
        "top": offset_mm,
        "unit": "mm",
        "when": "always",
    }


def build_resize_quickfix(plans: Mapping[int, PdfPagePlan], bleed_mm: float) -> dict[str, Any]:
    """QuickFix JSON для страниц PDF по их планам.

    ``scale_pages`` получает короткую и длинную сторону и сохраняет ориентацию
    страницы; ``canvas`` сдвигает края MediaBox (``set_page_box`` MediaBox от MediaBox,
    сдвиг со знаком); боксы задаются от MediaBox (проверено на pdfToolbox 17.0.682:
    положительный сдвиг в ``set_page_box`` — наружу), поэтому подходят и альбомным,
    и книжным страницам.
    """
    if not plans:
        raise ValueError("нет страниц для коррекции")
    edges = {tuple(sorted(plan.target_mm)) for plan in plans.values()}
    if len(edges) != 1:
        raise ValueError("страницы одного PDF приводятся к разным форматам")
    short_edge, long_edge = edges.pop()
    if short_edge - 2 * bleed_mm <= 0:
        raise ValueError(f"вылет {bleed_mm} мм больше половины формата {short_edge} мм")
    total = len(plans)

    by_mode: dict[str, list[int]] = {}
    enlarge: dict[tuple[float, float], list[int]] = {}
    canvas: dict[tuple[float, float, float, float], list[int]] = {}
    for number, plan in sorted(plans.items()):
        if plan.method == METHOD_REVEAL:
            key = (round(plan.enlarge_mm[0], 3), round(plan.enlarge_mm[1], 3))
            enlarge.setdefault(key, []).append(number)
        elif plan.method == METHOD_CANVAS:
            if plan.edges_mm is not None:  # по рамке клиента: (left, bottom, right, top)
                key = tuple(round(value, 3) for value in plan.edges_mm)
            else:
                side_w, side_h = round(plan.enlarge_mm[0], 3), round(plan.enlarge_mm[1], 3)
                key = (side_w, side_h, side_w, side_h)
            if any(key):  # страница уже точно в формате — MediaBox не трогаем
                canvas.setdefault(key, []).append(number)
        else:
            mode = "stretch_to_fill" if plan.method == METHOD_STRETCH else "fit_from_outside_cut_page"
            by_mode.setdefault(mode, []).append(number)

    fixes: list[dict[str, Any]] = []
    if enlarge:
        instructions = []
        for (side_w, side_h), pages in enlarge.items():
            selector = _selector(pages, total)
            for edges_name, amount in (("left_and_right", side_w), ("top_and_bottom", side_h)):
                if amount > 0:
                    instructions.append({
                        "page_selector": selector, "which_edges": edges_name,
                        "enlarge_by": amount, "unit": "mm",
                    })
        if instructions:
            fixes.append({"quickfix": "enlarge_pages", "version": "1.0", "instructions": instructions})
    if by_mode:
        fixes.append({
            "quickfix": "scale_pages",
            "version": "1.0",
            "instructions": [
                {
                    "page_selector": _selector(pages, total),
                    "short_edge": round(short_edge, 3),
                    "long_edge": round(long_edge, 3),
                    "unit": "mm",
                    "page_scale_mode": mode,
                }
                for mode, pages in by_mode.items()
            ],
        })
    if canvas:
        # Холст без масштабирования: MediaBox от MediaBox со сдвигом краёв (наружу — белые
        # поля, внутрь — обрезка). Отдельным QuickFix до итоговых боксов, чтобы CropBox,
        # BleedBox и TrimBox считались уже от нового MediaBox.
        fixes.append({
            "quickfix": "set_page_box",
            "version": "1.0",
            "instructions": [
                {
                    **_box("MediaBox", 0),
                    "page_selector": _selector(pages, total),
                    "left": left, "bottom": bottom, "right": right, "top": top,
                }
                for (left, bottom, right, top), pages in canvas.items()
            ],
        })
    fixes.append({
        "quickfix": "set_page_box",
        "version": "1.0",
        "instructions": [
            _box("CropBox", 0), _box("BleedBox", 0), _box("TrimBox", -round(bleed_mm, 3)),
        ],
    })
    return {"quickfixes": fixes}


def quickfix_variable(config: dict[str, Any]) -> str:
    """Компактный JSON для переменной профиля; длиннее лимита сервиса — ошибка."""
    value = json.dumps(config, separators=(",", ":"), ensure_ascii=False)
    if len(value) > MAX_VARIABLE_LENGTH:
        raise ValueError(
            f"QuickFix JSON {len(value)} символов длиннее лимита callas {MAX_VARIABLE_LENGTH}"
        )
    return value
