"""Печать красного заказа со сборкой итогового PDF («сборка при печати»).

Заказ, не прошедший локальную проверку, получает только диагностический PDF «как есть»
(``pdf_kind == "diagnostic"``, ``PDF/Failed``): без RGB → CMYK, снятия ICC, полных
допечатных проверок и контроля итогового PDF. Такой PDF в печать не идёт.

Оператор может отправить такой заказ в печать под свою ответственность: при подтверждении
итоговый PDF собирается обычным производственным путём (``BatchProcessor.create_forced_print_pdf``,
как есть, без масштабирования и без повышения разрешения), проверяется PitStop как новая
ревизия и только потом уходит в ``PDF/Print``.

Запрещают печать только две группы ошибок (``HARD_CODES``, всё неизвестное — тоже):
число сторон и страниц (нарушение правила страниц, нет face или back, лишние файлы) и
«печатать нечего» (файл нечитаем или не поддерживается, слои и альфа TIFF, сбой сборки).
Остальное — низкое разрешение, размер и отклонённая коррекция, цветовая модель,
ориентация, разные форматы сторон… — только окно подтверждения с перечнем ошибок
(``SOFT_CODES``).

Жёлтый (или зелёный) заказ с диагностическим PDF — заказ с локальными ошибками, у которого
PitStop диагностического PDF не нашёл ничего хуже предупреждения (ошибка макета при
диагностическом PDF становится предупреждением, см. ``completed_status`` в
``services/batch_adapter.py``). Диагностический файл в печать не идёт никогда: при одном
лишь низком разрешении итоговый PDF собирается без подтверждения (``print_build``), при
других мягких ошибках — с подтверждением оператора, как у красного заказа.
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .issue_groups import normalize_local_message
from .overprint import has_blocking_overprint

#: ``created_by_action`` ревизии PDF и код блокера / записи журнала.
FORCED_PRINT_BUILD = "forced_print_build"
#: То же для жёлтого заказа с диагностическим PDF: сборка при печати без подтверждения.
PRINT_BUILD = "print_build"
#: Статусы, при которых заказ печатается без подтверждения (``print_readiness``).
_PRINTABLE = frozenset({"passed", "warning"})

#: Коды ``services/issue_groups`` для низкого разрешения (растр и PDF).
LOW_DPI_CODES = frozenset({"low_dpi", "pdf_low_dpi"})
#: Коды ``services/issue_groups``: ошибки, при которых печать запрещена совсем.
HARD_CODES = frozenset({
    # Число сторон и страниц.
    "pdf_too_many_pages", "pdf_no_pages", "duplex_pages_required", "two_page_pdf_one_sided",
    "order_too_many_pages", "two_page_pdf_extra_sides", "multiple_two_page_pdf",
    "missing_face", "missing_back", "extra_back", "single_file_required",
    "multiple_face", "multiple_back", "multipage_file", "tiff_pages", "name_colors_mismatch",
    "colors_not_supported",
    # Печатать нечего: файл не прочитать, не собрать.
    "file_unreadable", "file_broken", "pdf_encrypted", "pdf_page_uninspectable", "unsupported_format",
    "file_too_large", "tiff_alpha", "tiff_layers", "pdf_build_missing", "processing_timeout",
    # Растр без разрешения: размер в мм неизвестен, страница PDF вышла бы 72-DPI заглушкой.
    "resolution_missing",
})
#: Ошибки, которые оператор может принять под свою ответственность (окно подтверждения).
SOFT_CODES = frozenset({
    "low_dpi", "pdf_low_dpi", "size_mismatch", "pdf_error", "pdf_page_size", "pdf_page_rotation",
    "correction_rejected", "colorspace_not_allowed", "pdf_unknown_colorspace", "pdf_rgb_raster",
    "orientation_mismatch", "mixed_formats", "customer_mismatch", "name_size_mismatch",
    "pdf_repaired", "side_rotated", "auto_rotate",
})
#: Ошибки обработки, не мешающие сборке: превью строятся заново по новой ревизии.
IGNORED_PROCESSING_CODES = frozenset({"preview_error"})

_PDF_LOW_DPI = re.compile(
    r"effective DPI (\d+(?:[.,]\d+)?); требуется не менее (\d+(?:[.,]\d+)?)", re.IGNORECASE
)
# «размер 301.7x214.7 мм; ожидается 301.0x214.0 мм: после коррекции эффективное разрешение
# 200 DPI ниже 250 DPI»: коррекцию размера отклонили из-за низкого разрешения — причина та же.
_CORRECTION_LOW_DPI = re.compile(
    r"размер .*после коррекции эффективное разрешение (\d+(?:[.,]\d+)?) DPI ниже (\d+(?:[.,]\d+)?) DPI",
    re.IGNORECASE,
)
_RASTER_LOW_DPI = re.compile(
    r"^разрешение (\d+(?:[.,]\d+)?)x(\d+(?:[.,]\d+)?) DPI; по обеим осям требуется не меньше "
    r"(\d+(?:[.,]\d+)?) DPI",
    re.IGNORECASE,
)


class ForcedPrintBuildError(RuntimeError):
    """Итоговый PDF для печати под ответственность оператора собрать нельзя (текст — оператору)."""


@dataclass(frozen=True)
class LowDpiAssessment:
    """Итог разбора локальных ошибок: только ли низкое разрешение."""

    eligible: bool
    #: Наименьшее найденное разрешение и норма профиля (для текста оператору).
    min_dpi: float | None = None
    required_dpi: float | None = None
    #: Коды ошибок, которые не являются низким разрешением (почему нельзя).
    blocking_codes: tuple[str, ...] = ()
    #: Сами сообщения о низком разрешении (для журнала).
    low_dpi_messages: tuple[str, ...] = ()
    #: Остальные принимаемые ошибки (размер, коррекция, цвет…): их надо показать в окне подтверждения.
    other_messages: tuple[str, ...] = ()

    @property
    def only_low_dpi(self) -> bool:
        """Все ошибки — низкое разрешение (тогда жёлтый заказ собирается без подтверждения)."""
        return self.eligible and not self.other_messages

    @property
    def all_messages(self) -> tuple[str, ...]:
        return (*self.low_dpi_messages, *self.other_messages)


@dataclass
class ForcedPrintBuild:
    """Результат сборки итогового PDF при печати (``BatchProcessorAdapter.build_forced_print_pdf``)."""

    pdf_path: Path
    prepress: dict[str, Any] | None = None
    color_conversion: dict[str, Any] | None = None
    warnings: list[str] = field(default_factory=list)
    assessment: LowDpiAssessment | None = None
    change_codes: set[int] = field(default_factory=set)


def _number(value: str) -> float:
    return float(value.replace(",", "."))


def _low_dpi_values(message: str) -> tuple[float, float] | None:
    """``(разрешение, норма)`` из сообщения о низком разрешении; ``None`` — не разобрано."""
    match = _CORRECTION_LOW_DPI.search(message)
    if match:
        return _number(match.group(1)), _number(match.group(2))
    match = _PDF_LOW_DPI.search(message)
    if match:
        return _number(match.group(1)), _number(match.group(2))
    match = _RASTER_LOW_DPI.search(message)
    if match:
        return min(_number(match.group(1)), _number(match.group(2))), _number(match.group(3))
    return None


def assess_local_errors(
    errors: Iterable[str], *, processing_errors: Iterable[str] = ()
) -> LowDpiAssessment:
    """Можно ли собрать итоговый PDF при печати под ответственность оператора.

    ``errors`` — ошибки заказа и его файлов; ``processing_errors`` — ошибки обработки
    (из них не мешают только ошибки превью). Ошибки делятся на низкое разрешение, прочие
    принимаемые (``SOFT_CODES``) и запрещающие (``HARD_CODES`` и всё неизвестное). Без единой
    ошибки заказ не подходит: печатать с ошибками здесь нечего.
    """
    blocking: list[str] = []
    low: list[str] = []
    other: list[str] = []
    values: list[tuple[float, float]] = []
    for message in errors:
        text = str(message or "").strip()
        if not text:
            continue
        code, _label = normalize_local_message(text)
        parsed = _low_dpi_values(text)
        if parsed is not None and _CORRECTION_LOW_DPI.search(text):
            # Размер отвергнут из-за разрешения: показываем его оператору целиком (какой размер
            # и какой ожидался), а разрешение учитываем как низкое.
            other.append(text)
            values.append(parsed)
        elif parsed is not None and code in LOW_DPI_CODES:
            low.append(text)
            values.append(parsed)
        elif code in SOFT_CODES and code not in HARD_CODES:
            other.append(text)
        else:
            blocking.append(code)
    for message in processing_errors:
        text = str(message or "").strip()
        if text and normalize_local_message(text)[0] not in IGNORED_PROCESSING_CODES:
            blocking.append(normalize_local_message(text)[0])
    if not low and not other and not blocking:
        blocking.append("no_local_errors")
    if blocking:
        return LowDpiAssessment(False, blocking_codes=tuple(dict.fromkeys(blocking)))
    return LowDpiAssessment(
        True,
        min_dpi=min((value for value, _ in values), default=None),
        required_dpi=max((required for _, required in values), default=None),
        low_dpi_messages=tuple(low),
        other_messages=tuple(other),
    )


def assess_order(order: Mapping[str, Any]) -> LowDpiAssessment:
    """Разбор DTO заказа: ошибки заказа, файлов и обработки; жёсткие запреты отдельно."""
    files = [item for item in order.get("files") or [] if isinstance(item, Mapping)]
    hard: list[str] = []
    if int(order.get("pending_confirmations") or 0) > 0 or any(
        item.get("resample_decision") == "ask_confirmation" for item in files
    ):
        hard.append("correction_confirmation_pending")
    if any(item.get("has_unflattened_layers") for item in files):
        hard.append("tiff_layers")
    if not files:
        hard.append("no_files")
    errors = [*list(order.get("errors") or []), *(e for item in files for e in item.get("errors") or [])]
    assessment = assess_local_errors(errors, processing_errors=order.get("processing_errors") or [])
    if hard:
        return LowDpiAssessment(
            False, blocking_codes=tuple(dict.fromkeys([*hard, *assessment.blocking_codes]))
        )
    return assessment


def assess_order_check(order: Any) -> LowDpiAssessment:
    """То же по заново осмотренному ``OrderCheck`` перед сборкой (повторная защита)."""
    from processing.models import has_page_rule_violation

    hard: list[str] = []
    if has_page_rule_violation(order):
        hard.append("page_rule_violation")
    if any(item.resample_decision == "ask_confirmation" for item in order.files):
        hard.append("correction_confirmation_pending")
    if any(item.has_unflattened_layers for item in order.files):
        hard.append("tiff_layers")
    if not order.files:
        hard.append("no_files")
    errors = [*order.errors, *(error for item in order.files for error in item.errors)]
    assessment = assess_local_errors(errors)
    if hard:
        return LowDpiAssessment(
            False, blocking_codes=tuple(dict.fromkeys([*hard, *assessment.blocking_codes]))
        )
    return assessment


def forced_build_assessment(order: Mapping[str, Any]) -> LowDpiAssessment | None:
    """Разбор для красного заказа с диагностическим PDF; ``None`` — не тот случай."""
    if order.get("status") != "error" or order.get("pdf_kind") != "diagnostic":
        return None
    return assess_order(order)


def print_build_assessment(order: Mapping[str, Any]) -> LowDpiAssessment | None:
    """Разбор для жёлтого (зелёного) заказа с диагностическим PDF; ``None`` — не тот случай.

    ``eligible`` — при печати собирается итоговый PDF (``PRINT_BUILD``); иначе печать
    заблокирована: диагностический PDF не печатается ни при каком статусе.
    """
    if order.get("status") not in _PRINTABLE or order.get("pdf_kind") != "diagnostic":
        return None
    return assess_order(order)


def diagnostic_blocked_message(assessment: LowDpiAssessment) -> str:
    """Почему жёлтый заказ с диагностическим PDF нельзя ни напечатать, ни собрать."""
    codes = ", ".join(assessment.blocking_codes) or "неизвестно"
    return (
        "Готового итогового PDF нет: у заказа только диагностический PDF «как есть», а "
        f"собрать итоговый при печати нельзя — есть ошибки, при которых печать запрещена ({codes}). "
        "Исправьте макет и повторите проверку."
    )


def _dpi(value: float | None) -> str:
    return "?" if value is None else f"{value:.0f}"


def _short(text: str, limit: int = 220) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def forced_build_message(order: Mapping[str, Any], assessment: LowDpiAssessment) -> str:
    """Текст подтверждения оператору."""
    if assessment.other_messages:
        shown = list(dict.fromkeys(assessment.other_messages))[:3]
        message = "Заказ с ошибками: " + " ".join(f"• {_short(item)}" for item in shown)
        if len(assessment.other_messages) > len(shown):
            message += f" … (всего {len(assessment.other_messages)})"
        if assessment.low_dpi_messages:
            message += (
                f" Низкое разрешение: от {_dpi(assessment.min_dpi)} DPI при норме "
                f"{_dpi(assessment.required_dpi)}."
            )
        crops = []
        for file in order.get("files") or []:
            if file.get("resample_decision") == "crop_on_print":
                width, height = file["resample_target_mm"]
                dx, dy = file["resample_crop_mm"]
                edges = []
                if dx > 0:
                    edges.append(f"по {dx / 2:g} мм слева и справа")
                if dy > 0:
                    edges.append(f"по {dy / 2:g} мм сверху и снизу")
                name = file["name"] if len(order["files"]) > 1 else f"макет заказа №{order['order_id']}"
                crops.append(f"{name} до {width:g}×{height:g} мм ({', '.join(edges)})")
        if crops:
            message += (
                " Обрезка по центру без масштабирования. Содержимое за краями будет удалено. "
                "Вы согласны обрезать " + ", ".join(crops) + " и отправить заказ в печать?"
            )
        else:
            message += " Будет собран итоговый PDF как есть, без масштабирования, и отправлен в печать под вашу ответственность."
    else:
        message = (
            f"Заказ с ошибками (низкое разрешение: от {_dpi(assessment.min_dpi)} DPI при норме "
            f"{_dpi(assessment.required_dpi)}). Будет собран итоговый PDF и отправлен в печать "
            "под вашу ответственность."
        )
    if has_blocking_overprint(order.get("prepress")):
        message += (
            " Также найден overprint (наложение красок): он останется в итоговом PDF."
        )
    return message


def blocking_message(assessment: LowDpiAssessment) -> str:
    """Почему заново осмотренный заказ нельзя собрать для печати."""
    codes = ", ".join(assessment.blocking_codes) or "неизвестно"
    return (
        "Итоговый PDF не собран: у заказа есть ошибки, при которых печать запрещена "
        f"({codes}). Исправьте макет и повторите проверку; заказ не отправлен в печать."
    )
