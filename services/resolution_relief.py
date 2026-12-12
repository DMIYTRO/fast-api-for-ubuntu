"""Снятие ложных находок PitStop 1150 «разрешение меньше 275 ppi» (см. CLAUDE.md).

PitStop считает 1150 по матрице изображения и порогом 275 ppi, а мы — порогом
``min_dpi`` профиля (250). Находка 1150 не влияет на статус, если КАЖДЫЙ её объект
совпал по рамке с изображением проверенного PDF, которое либо градиентная «лесенка»
(CorelDRAW пишет градиент картинкой 256×1: разрешение по тонкой оси не определено),
либо относится к группе с малой видимой площадью, либо имеет по матрице
разрешение не ниже ``min_dpi``. Не совпал хоть один объект или
объектов меньше, чем вхождений (PitStop отдаёт не более 100 локаций), — уровень остаётся.

Рамки PitStop — в пользовательском пространстве PDF (y вверх, pt), MuPDF — y вниз:
``y_pitstop = высота MediaBox - y_mupdf``. Страницы с ``/Rotate`` и со сдвинутым или
не совпадающим с MediaBox CropBox не сопоставляются.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from core.pdf_dpi_visibility import DPI_EPSILON, MAX_VISIBLE_SHARE, low_resolution_images, small_visible_area
from core.pdf_inspector import PdfInspection

logger = logging.getLogger("image_magic.resolution_relief")

RESOLUTION_ACTION_ID = "1150"
REASON_SMALL = "small_visible_area"
REASON_RAMP = "gradient_ramp"
REASON_ABOVE_MIN_DPI = "above_min_dpi"
BBOX_TOLERANCE_PT = 1.0
_BBOX_KEYS = ("min_x", "min_y", "max_x", "max_y")


@dataclass(frozen=True)
class ReliefImage:
    page: int
    bbox: tuple[float, float, float, float]  # пространство PDF: y вверх, pt
    reason: str | None  # None — изображение по-настоящему низкого разрешения


@dataclass(frozen=True)
class ResolutionReliefData:
    images: tuple[ReliefImage, ...]
    min_dpi: float


def relief_data(
    inspection: PdfInspection | None, min_dpi: float, area_limit: float = MAX_VISIBLE_SHARE,
) -> ResolutionReliefData | None:
    """Изображения проверенного PDF для сопоставления; ``None`` — нечего сопоставлять."""
    if inspection is None or inspection.encrypted or not inspection.pages:
        return None
    images: list[ReliefImage] = []
    for page in inspection.pages:
        if page.rotation or page.cropbox != page.mediabox:
            continue
        x0, y0, x1, y1 = page.mediabox
        if abs(x0) > 1e-3 or abs(y0) > 1e-3:
            continue
        height = y1 - y0
        low = low_resolution_images(page, min_dpi)
        exempt = small_visible_area(inspection.path, page, low, area_limit)
        for image in page.images:
            left, top, right, bottom = image.bbox
            dpis = [d for d in (image.effective_dpi_x, image.effective_dpi_y) if d is not None]
            if image.is_gradient_ramp:
                reason: str | None = REASON_RAMP
            elif dpis and min(dpis) + DPI_EPSILON >= min_dpi:
                reason = REASON_ABOVE_MIN_DPI
            elif exempt and image in low:
                reason = REASON_SMALL
            else:
                reason = None
            images.append(ReliefImage(page.page_number, (left, height - bottom, right, height - top), reason))
    return ResolutionReliefData(tuple(images), float(min_dpi)) if images else None


def _location_box(location: Any) -> tuple[int, tuple[float, float, float, float]] | None:
    if not isinstance(location, Mapping):
        return None
    page = location.get("page")
    bbox = location.get("bbox")
    if isinstance(page, bool) or not isinstance(page, int) or not isinstance(bbox, Mapping):
        return None
    try:
        values = tuple(float(bbox[key]) for key in _BBOX_KEYS)
    except (KeyError, TypeError, ValueError):
        return None
    return page, values  # type: ignore[return-value]


def relief_reason(issue: Mapping[str, Any], data: ResolutionReliefData | None) -> str | None:
    """Причина снять находку для всех сопоставленных объектов или ``None``."""
    if data is None or str(issue.get("action_id") or "").strip() != RESOLUTION_ACTION_ID:
        return None
    locations = issue.get("locations") or []
    try:
        occurrences = int(issue.get("occurrences") or 0)
    except (TypeError, ValueError):
        return None
    if not locations or len(locations) != occurrences:
        return None
    reasons: set[str] = set()
    for location in locations:
        parsed = _location_box(location)
        if parsed is None:
            return None
        page, box = parsed
        matched = [
            image for image in data.images
            if image.page == page
            and all(abs(a - b) <= BBOX_TOLERANCE_PT for a, b in zip(box, image.bbox))
        ]
        # Совпавших несколько (стопка одинаковых рамок) — все должны быть без претензий.
        if not matched or any(image.reason is None for image in matched):
            return None
        reasons.update(image.reason for image in matched if image.reason)
    if not reasons:
        return None
    if REASON_SMALL in reasons:
        return REASON_SMALL
    return REASON_RAMP if reasons == {REASON_RAMP} else REASON_ABOVE_MIN_DPI


def relief_for_pdf(
    path: Any, min_dpi: float, inspection: PdfInspection | None = None,
    area_limit: float = MAX_VISIBLE_SHARE,
) -> ResolutionReliefData | None:
    """``relief_data`` для PDF, который проверил PitStop; ошибка чтения — без послаблений."""
    try:
        if inspection is None:
            from core.pdf_inspector import inspect_pdf

            inspection = inspect_pdf(path)
        return relief_data(inspection, min_dpi, area_limit)
    except Exception:  # noqa: BLE001 — без данных находка просто сохраняет уровень
        logger.warning("resolution_relief.inspect_failed path=%s", path, exc_info=True)
        return None
