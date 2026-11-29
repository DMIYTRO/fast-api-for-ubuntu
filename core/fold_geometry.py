"""Геометрия линий сгиба (фальц/биг) в миллиметрах, без ImageMagick.

Все расчёты ведутся от обрезного формата: линии делят сторону обреза вдоль
оси (``width`` — линии вертикальные и делят ширину, ``height`` —
горизонтальные), а в координаты картинки превью (лист с вылетом) переводятся
сдвигом на вылет ``(лист − обрез) / 2``.

Оборот по умолчанию зеркальный (лист переворачивают вдоль линий сгиба):
позиция на обороте = длина − позиция на лице.  Ручные линии оператора задаются
в мм от края обреза лица вдоль оси.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any


FOLD_TYPES = ("half-fold", "c-fold", "z-fold", "gate-fold", "crease")
SUPPORTED_FOLD_TYPES = frozenset(FOLD_TYPES)
AXES = ("width", "height")
MIN_PANEL_MM = 5.0
MAX_FOLD_COUNT = 10
# Внутренняя (вкладываемая) панель намотки уже на 2 мм за каждый вложенный сгиб.
C_FOLD_STEP_MM = 2.0
C_FOLD_MIN_PANEL_MM = 10.0
# Сторона «квадратная», если стороны обреза отличаются меньше чем на это.
_EPSILON_MM = 1e-6


@dataclass(frozen=True)
class FoldSpec:
    """Что и как сгибать: тип, число сгибов, ось, ручные линии, оборот."""

    fold_type: str
    count: int = 1
    axis: str | None = None
    lines_mm: tuple[float, ...] | None = None
    back_mirrored: bool = True

    def __post_init__(self) -> None:
        if self.fold_type not in SUPPORTED_FOLD_TYPES:
            raise ValueError(
                f"Неизвестный тип сгиба: {self.fold_type!r}. "
                f"Допустимо: {', '.join(FOLD_TYPES)}."
            )
        if self.axis is not None and self.axis not in AXES:
            raise ValueError(
                f"Неизвестная ось сгиба: {self.axis!r}. Допустимо: width или height."
            )
        if self.fold_type == "half-fold":
            object.__setattr__(self, "count", 1)
        elif self.fold_type == "gate-fold":
            object.__setattr__(self, "count", 2)
        elif not isinstance(self.count, int) or isinstance(self.count, bool) or not (
            1 <= self.count <= MAX_FOLD_COUNT
        ):
            raise ValueError(
                f"Число сгибов должно быть от 1 до {MAX_FOLD_COUNT}, получено {self.count!r}."
            )
        if self.lines_mm is not None:
            lines = tuple(float(value) for value in self.lines_mm)
            if len(lines) != self.line_count:
                raise ValueError(
                    f"Для этого сгиба нужно линий: {self.line_count}, передано: {len(lines)}."
                )
            object.__setattr__(self, "lines_mm", lines)
        object.__setattr__(self, "back_mirrored", bool(self.back_mirrored))

    @property
    def line_count(self) -> int:
        return line_count(self.fold_type, self.count)

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "FoldSpec":
        """Спецификация из словаря ``{type, count, axis, lines_mm, back_mirrored}``."""
        fold_type = str(value.get("type", value.get("fold_type", "")) or "")
        raw_count = value.get("count", value.get("fold_count"))
        if fold_type in {"half-fold", "gate-fold"}:
            count = 1 if fold_type == "half-fold" else 2
        else:
            try:
                count = int(raw_count)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                raise ValueError(f"Число сгибов должно быть целым, получено {raw_count!r}.") from None
        axis = value.get("axis")
        lines = value.get("lines_mm")
        return cls(
            fold_type=fold_type,
            count=count,
            axis=str(axis) if axis is not None else None,
            lines_mm=tuple(float(item) for item in lines) if lines is not None else None,
            back_mirrored=bool(value.get("back_mirrored", True)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": self.fold_type,
            "count": self.count,
            "axis": self.axis,
            "lines_mm": list(self.lines_mm) if self.lines_mm is not None else None,
            "back_mirrored": self.back_mirrored,
        }


def line_count(fold_type: str, count: int) -> int:
    """Число линий сгиба для типа: пополам — 1, окно — 2, иначе ``count``."""
    if fold_type == "half-fold":
        return 1
    if fold_type == "gate-fold":
        return 2
    return int(count)


def resolve_axis(axis: str | None, trim_w: float, trim_h: float) -> str:
    """``None`` → линии делят длинную сторону (квадрат → ``width``), иначе как задано."""
    if axis is None:
        return "width" if float(trim_w) >= float(trim_h) else "height"
    if axis not in AXES:
        raise ValueError(f"Неизвестная ось сгиба: {axis!r}. Допустимо: width или height.")
    return axis


def panel_widths_mm(fold_type: str, count: int, span_mm: float) -> list[float]:
    """Ширины панелей (мм) вдоль оси для расчётной раскладки, на лице."""
    span = float(span_mm)
    if span <= 0:
        raise ValueError("Длина стороны под сгиб должна быть больше нуля.")
    if fold_type == "half-fold":
        return [span / 2.0, span / 2.0]
    if fold_type == "gate-fold":
        return [span / 4.0, span / 2.0, span / 4.0]
    panels = int(count) + 1
    if fold_type in {"z-fold", "crease"}:
        return [span / panels] * panels
    if fold_type != "c-fold":
        raise ValueError(f"Неизвестный тип сгиба: {fold_type!r}.")

    # Формула фальц-калькулятора, в реальных мм обрезного формата.
    base = span / panels
    step = C_FOLD_STEP_MM
    if panels == 3:
        return [base - step, base, base + step]
    if panels == 4:
        return [base - 2 * step, base - step, base, base + 3 * step]
    widths: list[float] = []
    deduction = 0.0
    for index in range(panels - 1):
        amount = max(0.0, (panels - 1 - index) * step - (step if panels > 4 else 0.0))
        widths.append(max(C_FOLD_MIN_PANEL_MM, base - amount))
        deduction += base - widths[-1]
    widths.append(base + deduction)
    return widths


def validate_lines_mm(
    lines_mm: Sequence[float], expected_count: int, span_mm: float
) -> tuple[float, ...]:
    """Проверить ручные линии (мм от края обреза лица); ``ValueError`` по-русски."""
    try:
        lines = tuple(float(value) for value in lines_mm)
    except (TypeError, ValueError):
        raise ValueError("Позиции линий сгиба должны быть числами в мм.") from None
    if len(lines) != expected_count:
        raise ValueError(
            f"Для этого сгиба нужно линий: {expected_count}, передано: {len(lines)}."
        )
    span = float(span_mm)
    for value in lines:
        if not (0.0 < value < span):
            raise ValueError(
                f"Линия сгиба {value:g} мм выходит за обрезной формат (0–{span:g} мм)."
            )
    if any(later <= earlier for earlier, later in zip(lines, lines[1:])):
        raise ValueError("Линии сгиба должны идти по возрастанию.")
    edges = (0.0, *lines, span)
    for left, right in zip(edges, edges[1:]):
        if right - left < MIN_PANEL_MM - 1e-9:
            raise ValueError(
                f"Панель между {left:g} и {right:g} мм уже {MIN_PANEL_MM:g} мм."
            )
    return lines


def fold_lines_trim_mm(spec: FoldSpec, span_mm: float, side: str = "face") -> list[float]:
    """Линии в мм от края обреза вдоль оси, по возрастанию, для стороны ``side``.

    Ручные линии ``spec.lines_mm`` проверяются по ``span_mm``.  Оборот при
    ``back_mirrored`` — ``span − x``, иначе как на лице.
    """
    span = float(span_mm)
    if spec.lines_mm is not None:
        face = list(validate_lines_mm(spec.lines_mm, spec.line_count, span))
    else:
        cursor = 0.0
        face = []
        for width in panel_widths_mm(spec.fold_type, spec.count, span)[:-1]:
            cursor += width
            face.append(cursor)
    if str(side).casefold() == "back" and spec.back_mirrored:
        return sorted(span - value for value in face)
    return face


def orient_trim(
    trim_mm: Sequence[float] | None, sheet_mm: Sequence[float]
) -> tuple[float, float]:
    """Обрезной формат в ориентации картинки (ближайшей к листу); ``None`` → лист."""
    sheet_w, sheet_h = float(sheet_mm[0]), float(sheet_mm[1])
    if trim_mm is None:
        return sheet_w, sheet_h
    trim_w, trim_h = float(trim_mm[0]), float(trim_mm[1])
    if trim_w <= 0 or trim_h <= 0:
        return sheet_w, sheet_h
    straight = abs(sheet_w - trim_w) + abs(sheet_h - trim_h)
    rotated = abs(sheet_w - trim_h) + abs(sheet_h - trim_w)
    return (trim_h, trim_w) if rotated < straight else (trim_w, trim_h)


@dataclass(frozen=True)
class SheetLayout:
    """Раскладка сгиба на одной картинке превью, мм от левого/верхнего края."""

    side: str
    sheet_mm: tuple[float, float]
    trim_box_mm: tuple[float, float, float, float]
    safe_zone_mm: float
    axis: str
    lines_mm: tuple[float, ...]
    panels_mm: tuple[tuple[float, float], ...]
    safe_boxes_mm: tuple[tuple[float, float, float, float], ...]
    lines_custom: bool = False

    @property
    def trim_lines_mm(self) -> tuple[float, ...]:
        """Линии в мм от края обреза (а не листа) вдоль оси."""
        offset = self.trim_box_mm[0] if self.axis == "width" else self.trim_box_mm[1]
        return tuple(value - offset for value in self.lines_mm)

    def to_dict(self) -> dict[str, Any]:
        return {
            "side": self.side,
            "sheet_mm": [_round(value) for value in self.sheet_mm],
            "trim_box_mm": [_round(value) for value in self.trim_box_mm],
            "safe_zone_mm": _round(self.safe_zone_mm),
            "axis": self.axis,
            "lines_mm": [_round(value) for value in self.lines_mm],
            "panels_mm": [[_round(a), _round(b)] for a, b in self.panels_mm],
            "safe_boxes_mm": [[_round(value) for value in box] for box in self.safe_boxes_mm],
            "lines_custom": self.lines_custom,
        }


def _round(value: float) -> float:
    return round(float(value), 3)


def sheet_layout(
    sheet_mm: Sequence[float],
    trim_mm: Sequence[float] | None,
    spec: FoldSpec,
    side: str = "face",
    safe_zone_mm: float = 4.0,
) -> SheetLayout:
    """Раскладка сгиба на одной картинке.

    ``sheet_mm`` — размер картинки (лист с вылетом); ``trim_mm`` — обрезной
    формат (в любой ориентации, выбирается ближайшая к листу) или ``None``
    (обрез = лист).  Сдвиг на вылет = (лист − обрез) / 2 по каждой оси;
    если обрез больше листа по оси, по этой оси обрез = лист.

    Зоны безопасности: внутри каждой панели и в пределах обреза; от края
    листа — ``safe_zone_mm`` (как обычная рамка безопасности, не ближе края
    обреза), от линии сгиба — ``safe_zone_mm`` с каждой стороны.

    Ручные линии, которые не подходят к стороне этой картинки (другая длина
    по оси), заменяются расчётными (``lines_custom=False``); для проверки
    ввода оператора используйте ``validate_lines_mm``.
    """
    sheet_w, sheet_h = float(sheet_mm[0]), float(sheet_mm[1])
    if sheet_w <= 0 or sheet_h <= 0:
        raise ValueError("Размер картинки превью должен быть больше нуля.")
    trim_w, trim_h = orient_trim(trim_mm, (sheet_w, sheet_h))
    offset_x = (sheet_w - trim_w) / 2.0
    offset_y = (sheet_h - trim_h) / 2.0
    if offset_x < 0:
        offset_x, trim_w = 0.0, sheet_w
    if offset_y < 0:
        offset_y, trim_h = 0.0, sheet_h
    trim_box = (offset_x, offset_y, offset_x + trim_w, offset_y + trim_h)

    axis = resolve_axis(spec.axis, trim_w, trim_h)
    span = trim_w if axis == "width" else trim_h
    offset = offset_x if axis == "width" else offset_y
    side_key = "back" if str(side).casefold() == "back" else "face"

    custom = spec.lines_mm is not None
    try:
        trim_lines = fold_lines_trim_mm(spec, span, side_key)
    except ValueError:
        if not custom:
            raise
        custom = False
        trim_lines = fold_lines_trim_mm(
            FoldSpec(spec.fold_type, spec.count, spec.axis, None, spec.back_mirrored),
            span,
            side_key,
        )

    lines = tuple(offset + value for value in trim_lines)
    edges = (trim_box[0] if axis == "width" else trim_box[1], *lines,
             trim_box[2] if axis == "width" else trim_box[3])
    panels = tuple((a, b) for a, b in zip(edges, edges[1:]))

    safe = max(0.0, float(safe_zone_mm))
    # Внешняя граница зоны безопасности — как у обычной рамки (от края листа),
    # но не за краем обреза.
    outer = (
        max(trim_box[0], safe),
        max(trim_box[1], safe),
        min(trim_box[2], sheet_w - safe),
        min(trim_box[3], sheet_h - safe),
    )
    safe_boxes: list[tuple[float, float, float, float]] = []
    for index, (start, end) in enumerate(panels):
        if axis == "width":
            x0 = outer[0] if index == 0 else start + safe
            x1 = outer[2] if index == len(panels) - 1 else end - safe
            box = (x0, outer[1], x1, outer[3])
        else:
            y0 = outer[1] if index == 0 else start + safe
            y1 = outer[3] if index == len(panels) - 1 else end - safe
            box = (outer[0], y0, outer[2], y1)
        if box[2] > box[0] and box[3] > box[1]:
            safe_boxes.append(box)

    return SheetLayout(
        side=side_key,
        sheet_mm=(sheet_w, sheet_h),
        trim_box_mm=trim_box,
        safe_zone_mm=safe,
        axis=axis,
        lines_mm=lines,
        panels_mm=panels,
        safe_boxes_mm=tuple(safe_boxes),
        lines_custom=custom,
    )
