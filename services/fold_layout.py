"""Раскладка линий сгиба заказа: авто, правка оператора, DTO ``fold_layout``.

Автоматическая раскладка берётся из постпечатки Sborka (``postpress.fold``,
``services/postpress.py``); оператор может заменить её своей
(``order["fold_override"]`` = ``{type, count, axis, lines_mm, back_mirrored, by, at,
version}`` — обычный order extra конверта прогона, без миграции). Геометрия —
``core/fold_geometry.py``; у каждого превью заказа со сгибом лежит «база» без
разметки (``core/preview_cache.fold_base_path``) с JSON-сайдкаром, из которой
превью перерисовываются без callas (``core/preview_generator.rebake_fold_preview``).

Здесь — чистые функции над сохранённым dict заказа (ими пользуются и адаптер
проверки, и пересборка ревизии PDF, и HTTP-ручки ``server/fold_routes.py``) и
``FoldLayoutService`` — сохранение/сброс правки с перерисовкой превью и событием
``order.fold_layout``.
"""

from __future__ import annotations

import logging
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from core.fold_geometry import (
    MAX_FOLD_COUNT,
    SUPPORTED_FOLD_TYPES,
    FoldSpec,
    orient_trim,
    resolve_axis,
    sheet_layout,
    validate_lines_mm,
)
from core.preview_cache import fold_base_meta_path, fold_base_path
from core.preview_generator import read_fold_base, rebake_fold_preview

logger = logging.getLogger("image_magic.fold_layout")

#: Ключ правки оператора в сохранённом заказе.
FOLD_OVERRIDE_KEY = "fold_override"
#: Счётчик версий раскладки: растёт и при сбросе на авто (тогда правки уже нет).
FOLD_VERSION_KEY = "fold_layout_version"
#: Поля правки оператора, которые заменяют автоматические.
FOLD_OVERRIDE_KEYS = ("type", "count", "axis", "lines_mm", "back_mirrored")
#: Событие сохранения/сброса раскладки (журнал: ``fold_layout_changed``).
FOLD_EVENT = "order.fold_layout"
OPERATOR_NAME = "оператор"

FOLD_TYPE_LABELS = {
    "half-fold": "пополам",
    "c-fold": "намотка",
    "z-fold": "гармошка",
    "gate-fold": "окно",
    "crease": "биговка",
}
AXIS_LABELS = {"width": "вертикально", "height": "горизонтально"}

# Статусы, в которых заказ ещё обрабатывается проверкой.
_PROCESSING_STATUSES = frozenset({
    "detected", "processing", "correction_confirmed", "correction_rejected",
})
_TERMINAL_RUN_STATUSES = frozenset({"completed", "failed", "cancelled"})

IN_PROGRESS_MESSAGE = "Заказ ещё проверяется: дождитесь окончания обработки и повторите."
WAITING_MESSAGE = (
    "Заказ ждёт решения по коррекции размера: сначала нажмите «Применить» или «Отклонить»."
)
PRINTED_MESSAGE = "Заказ уже передан в печать: раскладку сгиба изменить нельзя."
RETURNED_MESSAGE = "Заказ уже возвращён на доработку: раскладку сгиба изменить нельзя."
CANCELLED_MESSAGE = "Заказ отменён клиентом: раскладка сгиба не нужна."
NO_FOLD_MESSAGE = "У заказа нет сгиба или биговки: раскладку сгиба менять нечего."
NO_BASE_MESSAGE = (
    "Превью создано до обновления — перепроверьте заказ, чтобы править линии сгиба."
)
BUSY_MESSAGE = "Над заказом уже выполняется другое действие: повторите позже."


class FoldLayoutError(Exception):
    """Отказ правки сгиба: HTTP-статус, код и текст для оператора."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


# --------------------------------------------------------------------- overlay


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def postpress_fold(postpress: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    fold = _mapping(postpress).get("fold")
    return fold if isinstance(fold, Mapping) else None


def fold_overlay(
    postpress: Mapping[str, Any] | None, override: Mapping[str, Any] | None = None
) -> dict[str, Any] | None:
    """Настройки отрисовки сгиба (без обреза и сторон) из постпечатки и правки.

    ``None`` — только у заказа без сгиба. Сгиб, который нельзя нарисовать
    (неизвестный тип, нужно подтверждение, неверное число), даёт ``draw: False``:
    превью получает обычные рамки, но база для редактора сохраняется. Правка
    оператора (``type``, ``count``, ``axis``, ``lines_mm``, ``back_mirrored``)
    заменяет соответствующие поля; правка с ``type`` снимает ``needs_confirmation``.
    Ось без правки — авто (``None``).
    """
    fold = postpress_fold(postpress)
    if fold is None:
        return None
    values: dict[str, Any] = {
        "type": fold.get("type"),
        "count": fold.get("count"),
        "axis": None,
        "lines_mm": None,
        "back_mirrored": True,
    }
    needs_confirmation = bool(fold.get("needs_confirmation"))
    if override:
        for key in FOLD_OVERRIDE_KEYS:
            if key in override:
                values[key] = override[key]
        if override.get("type"):
            needs_confirmation = False
    fold_type = values["type"]
    count = values["count"]
    if fold_type == "half-fold":
        count = 1
    elif fold_type == "gate-fold":
        count = 2
    drawable = (
        not needs_confirmation
        and fold_type in SUPPORTED_FOLD_TYPES
        and isinstance(count, int)
        and not isinstance(count, bool)
        and 1 <= count <= MAX_FOLD_COUNT
    )
    lines = values["lines_mm"]
    try:
        lines_mm = [float(item) for item in lines] if lines else None
    except (TypeError, ValueError):
        lines_mm = None
    return {
        "type": fold_type if isinstance(fold_type, str) else "unknown",
        "count": count if isinstance(count, int) and not isinstance(count, bool) else 0,
        "confirmed": drawable,
        "draw": drawable,
        "axis": values["axis"] if values["axis"] in {"width", "height"} else None,
        "lines_mm": lines_mm,
        "back_mirrored": bool(values["back_mirrored"]),
    }


def stored_override(order: Mapping[str, Any]) -> dict[str, Any] | None:
    value = order.get(FOLD_OVERRIDE_KEY)
    return dict(value) if isinstance(value, Mapping) and value.get("type") else None


def _file_side(item: Mapping[str, Any]) -> str:
    return str(item.get("side") or _mapping(item.get("parsed")).get("side") or "").casefold()


def _file_trim(item: Mapping[str, Any]) -> list[float] | None:
    parsed = _mapping(item.get("parsed"))
    width, height = parsed.get("width_mm"), parsed.get("height_mm")
    try:
        if width and height and float(width) > 0 and float(height) > 0:
            return [float(width), float(height)]
    except (TypeError, ValueError):
        return None
    return None


def order_trim_mm(order: Mapping[str, Any]) -> list[float] | None:
    """Обрезной формат заказа (имя файла лица) для страниц итогового PDF."""
    files = [item for item in order.get("files") or () if isinstance(item, Mapping)]
    for item in sorted(files, key=lambda entry: 0 if _file_side(entry) == "face" else 1):
        trim = _file_trim(item)
        if trim is not None:
            return trim
    return None


def pdf_fold_overlay(order: Mapping[str, Any]) -> dict[str, Any] | None:
    """Разметка сгиба для превью PDF заказа (ревизия, сборка при печати) с правкой.

    Как ``BatchProcessorAdapter._fold_overlay_for_pdf``, но над сохранённым dict:
    обрез — по имени файла лица, стороны страниц — 2-страничный PDF (1 лицо,
    2 оборот) или файлы по порядку «лицо, затем оборот».
    """
    overlay = fold_overlay(order.get("postpress"), stored_override(order))
    if overlay is None:
        return None
    trim = order_trim_mm(order)
    if trim is not None:
        overlay["trim_mm"] = trim
    files = [item for item in order.get("files") or () if isinstance(item, Mapping)]
    if len(files) == 1 and int(files[0].get("page_count") or 0) == 2:
        overlay["page_sides"] = {1: "face", 2: "back"}
        return overlay
    ordered = sorted(files, key=lambda entry: 0 if _file_side(entry) == "face" else 1)
    overlay["page_sides"] = {
        index: (_file_side(item) or "face") for index, item in enumerate(ordered, start=1)
    }
    return overlay


def page_overlay(overlay: Mapping[str, Any] | None, page_number: int) -> dict[str, Any] | None:
    """Разметка одной страницы: сторона из ``page_sides``."""
    if overlay is None:
        return None
    resolved = dict(overlay)
    page_sides = resolved.pop("page_sides", None)
    if isinstance(page_sides, Mapping):
        side = page_sides.get(page_number, page_sides.get(str(page_number)))
        if side:
            resolved["side"] = side
    return resolved


# --------------------------------------------------------------- base previews


_BASE_CACHE: "OrderedDict[str, tuple[tuple[int, int], dict[str, Any] | None]]" = OrderedDict()
_BASE_CACHE_LOCK = threading.Lock()
_BASE_CACHE_SIZE = 512


def read_base(preview_path: str | Path) -> dict[str, Any] | None:
    """Сайдкар базы превью (кэш по mtime/размеру сайдкара) или ``None``."""
    meta_path = fold_base_meta_path(preview_path)
    try:
        stat = meta_path.stat()
    except OSError:
        return None
    stamp = (stat.st_mtime_ns, stat.st_size)
    key = str(meta_path)
    with _BASE_CACHE_LOCK:
        cached = _BASE_CACHE.get(key)
        if cached is not None and cached[0] == stamp:
            _BASE_CACHE.move_to_end(key)
            meta = cached[1]
            return deepcopy(meta) if meta is not None and fold_base_path(preview_path).is_file() else None
    meta = read_fold_base(preview_path)
    with _BASE_CACHE_LOCK:
        _BASE_CACHE[key] = (stamp, meta)
        _BASE_CACHE.move_to_end(key)
        while len(_BASE_CACHE) > _BASE_CACHE_SIZE:
            _BASE_CACHE.popitem(last=False)
    return deepcopy(meta) if meta is not None else None


def _order_previews(order: Mapping[str, Any]) -> list[str]:
    return [str(path) for path in order.get("preview_paths") or () if path]


def _file_preview(item: Mapping[str, Any], order: Mapping[str, Any]) -> str | None:
    """Превью файла без ``page`` — как ``GET /api/files/{id}/preview``."""
    preview = item.get("preview_path")
    if preview:
        return str(preview)
    previews = _order_previews(order)
    side = _mapping(item.get("parsed")).get("side")
    return next(
        (path for path in previews if side and str(side) in Path(path).stem),
        previews[0] if previews else None,
    )


def side_preview_paths(order: Mapping[str, Any]) -> dict[str, str]:
    """Превью, которые карточка показывает для лица и оборота (``PreviewViewer.vue``).

    Двухстраничный PDF с превью обеих страниц — страницы 1 и 2; иначе файл лица
    и файл оборота; без сторон в именах — первый файл как лицо.
    """
    files = [item for item in order.get("files") or () if isinstance(item, Mapping)]
    for item in files:
        paths = [str(path) for path in item.get("preview_paths") or () if path]
        if int(item.get("page_count") or 0) == 2 and len(paths) >= 2:
            return {"face": paths[0], "back": paths[1]}
    face = next((item for item in files if _file_side(item) == "face"), None)
    back = next((item for item in files if _file_side(item) == "back"), None)
    result: dict[str, str] = {}
    if face is None and back is None:
        if files and (preview := _file_preview(files[0], order)):
            result["face"] = preview
        return result
    if face is not None and (preview := _file_preview(face, order)):
        result["face"] = preview
    if back is not None and (preview := _file_preview(back, order)):
        result["back"] = preview
    return result


def all_preview_paths(order: Mapping[str, Any]) -> list[str]:
    """Все превью заказа (итоговые и исходные, все страницы), без повторов."""
    seen: dict[str, None] = {}
    for path in _order_previews(order):
        seen.setdefault(path, None)
    for item in order.get("files") or ():
        if not isinstance(item, Mapping):
            continue
        for path in [item.get("preview_path"), *(item.get("preview_paths") or ())]:
            if path:
                seen.setdefault(str(path), None)
    return list(seen)


def _inside(path: Path, root: Path | None) -> bool:
    if root is None:
        return True
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (OSError, ValueError):
        return False


def side_bases(
    order: Mapping[str, Any], input_root: Path | None = None
) -> dict[str, tuple[Path, dict[str, Any]]]:
    """Сторона → (превью, сайдкар базы) для показываемых превью, у которых есть база."""
    result: dict[str, tuple[Path, dict[str, Any]]] = {}
    for side, preview in side_preview_paths(order).items():
        path = Path(preview)
        if not _inside(path, input_root):
            continue
        meta = read_base(path)
        if meta is not None:
            result[side] = (path, meta)
    return result


def base_image_path(
    order: Mapping[str, Any], side: str, input_root: Path | None = None
) -> Path | None:
    """Базовая картинка стороны (внутри входной папки прогона) или ``None``."""
    entry = side_bases(order, input_root).get(side)
    if entry is None:
        return None
    base = fold_base_path(entry[0])
    if not base.is_file() or not _inside(base, input_root):
        return None
    return base


# ---------------------------------------------------------------------- layout


def _spec(overlay: Mapping[str, Any]) -> FoldSpec | None:
    if not overlay.get("draw"):
        return None
    try:
        return FoldSpec(
            fold_type=str(overlay["type"]),
            count=int(overlay["count"]),
            axis=overlay.get("axis"),
            lines_mm=tuple(overlay["lines_mm"]) if overlay.get("lines_mm") else None,
            back_mirrored=bool(overlay.get("back_mirrored", True)),
        )
    except (TypeError, ValueError):
        return None


def _float_pair(value: Any) -> tuple[float, float] | None:
    try:
        items = [float(item) for item in value]
    except (TypeError, ValueError):
        return None
    if len(items) != 2 or items[0] <= 0 or items[1] <= 0:
        return None
    return items[0], items[1]


def _r(value: float) -> float:
    return round(float(value), 3)


def side_layout(
    meta: Mapping[str, Any], overlay: Mapping[str, Any], side: str
) -> dict[str, Any] | None:
    """Раскладка стороны по сайдкару базы с текущими настройками (мм листа превью)."""
    sheet = _float_pair(meta.get("sheet_mm"))
    if sheet is None:
        return None
    trim = _float_pair(meta.get("trim_mm")) if meta.get("trim_mm") else None
    try:
        safe = float(meta.get("safe_zone_mm", 4.0))
    except (TypeError, ValueError):
        safe = 4.0
    geometry_side = str(meta.get("side") or side or "face")
    spec = _spec(overlay)
    if spec is not None:
        try:
            layout = sheet_layout(sheet, trim, spec, geometry_side, safe).to_dict()
        except ValueError as exc:
            logger.warning("fold_layout.side_failed side=%s error=%s", side, exc)
            spec = None
        else:
            layout["side"] = side
            return layout
    # Нечего рисовать (тип не выбран): лист, обрез и ось, без линий.
    trim_w, trim_h = orient_trim(trim, sheet)
    offset_x, offset_y = (sheet[0] - trim_w) / 2.0, (sheet[1] - trim_h) / 2.0
    if offset_x < 0:
        offset_x, trim_w = 0.0, sheet[0]
    if offset_y < 0:
        offset_y, trim_h = 0.0, sheet[1]
    box = (offset_x, offset_y, offset_x + trim_w, offset_y + trim_h)
    axis_value = overlay.get("axis") if overlay.get("axis") in {"width", "height"} else None
    axis = resolve_axis(axis_value, trim_w, trim_h)
    start, end = (box[0], box[2]) if axis == "width" else (box[1], box[3])
    return {
        "side": side,
        "sheet_mm": [_r(sheet[0]), _r(sheet[1])],
        "trim_box_mm": [_r(value) for value in box],
        "safe_zone_mm": _r(safe),
        "axis": axis,
        "lines_mm": [],
        "panels_mm": [[_r(start), _r(end)]],
        "safe_boxes_mm": [],
        "lines_custom": False,
    }


def fold_label(fold_type: str, count: int, operation: str, fallback: str | None = None) -> str:
    """Подпись сгиба: «Сгиб: намотка · 2», для биговки — «Биговка · 3»."""
    if fold_type == "crease":
        return f"Биговка · {count}"
    type_label = FOLD_TYPE_LABELS.get(fold_type)
    if type_label:
        return f"{operation}: {type_label} · {count}"
    return str(fallback or f"{operation}: схема")


def edit_block_reason(
    order: Mapping[str, Any], *, run_status: str | None, in_progress: bool = False
) -> str | None:
    """Почему раскладку сгиба сейчас нельзя менять (без проверки баз), или ``None``."""
    status = str(order.get("status") or "")
    if in_progress or status in _PROCESSING_STATUSES:
        return IN_PROGRESS_MESSAGE
    if status == "waiting_confirmation" and str(run_status or "") not in _TERMINAL_RUN_STATUSES:
        return WAITING_MESSAGE
    if status == "accepted_for_print":
        return PRINTED_MESSAGE
    if status == "returned_for_rework":
        return RETURNED_MESSAGE
    if status == "cancelled" or order.get("sborka_cancelled"):
        return CANCELLED_MESSAGE
    return None


_STORED = object()


def layout_version(order: Mapping[str, Any], override: Mapping[str, Any] | None = None) -> str:
    stored = stored_override(order)
    candidates = [order.get(FOLD_VERSION_KEY), (stored or {}).get("version"), (override or {}).get("version")]
    numbers = []
    for value in candidates:
        try:
            numbers.append(int(value))
        except (TypeError, ValueError):
            continue
    return str(max(numbers, default=0))


def build_fold_layout(
    order: Mapping[str, Any],
    *,
    run_id: str,
    run_status: str | None = None,
    in_progress: bool = False,
    input_root: Path | None = None,
    override: Any = _STORED,
) -> dict[str, Any] | None:
    """DTO ``fold_layout`` заказа (контракт в ``docs/plan-2026-11-29-fold-layout.md``).

    ``None`` — у заказа нет ``postpress.fold``. ``override`` по умолчанию —
    сохранённая правка; ``POST …/fold/preview`` передаёт сюда тело запроса
    (``source`` тогда ``operator``). Стороны — из сайдкаров баз показываемых
    превью, без базы сторона отсутствует.
    """
    fold = postpress_fold(order.get("postpress"))
    if fold is None:
        return None
    saved = stored_override(order)
    effective = saved if override is _STORED else (dict(override) if override else None)
    overlay = fold_overlay(order.get("postpress"), effective) or {}
    fold_type = str(overlay.get("type") or "unknown")
    count = int(overlay.get("count") or 0)
    operation = "Биг" if fold_type == "crease" else str(fold.get("operation") or "Сгиб")
    aggregate = str(order.get("aggregate_id") or order.get("order_id") or "")
    base = (
        f"/api/checks/{quote(str(run_id), safe='')}/orders/{quote(aggregate, safe='')}"
        "/fold/base?side="
    )
    sides: dict[str, Any] = {}
    for side, (_preview, meta) in side_bases(order, input_root).items():
        layout = side_layout(meta, overlay, side)
        if layout is None:
            continue
        layout["base_url"] = f"{base}{side}"
        sides[side] = layout
    reason = edit_block_reason(order, run_status=run_status, in_progress=in_progress)
    if reason is None and not sides:
        reason = NO_BASE_MESSAGE
    axis_override = overlay.get("axis") if effective else None
    face = sides.get("face") or next(iter(sides.values()), None)
    if axis_override:
        axis = axis_override
    elif face is not None:
        axis = face["axis"]
    else:
        trim = order_trim_mm(order)
        axis = resolve_axis(None, trim[0], trim[1]) if trim else "width"
    return {
        "type": fold_type,
        "count": count,
        "operation": operation,
        "label": fold_label(fold_type, count, operation, fold.get("label")),
        "axis": axis,
        "axis_override": axis_override,
        "source": "operator" if effective else "auto",
        "back_mirrored": bool(overlay.get("back_mirrored", True)),
        "lines_custom": bool(overlay.get("lines_mm")) and bool(face and face.get("lines_custom")),
        "needs_confirmation": bool(fold.get("needs_confirmation")) and not (effective or {}).get("type"),
        "drawable": bool(overlay.get("draw")),
        "editable": reason is None,
        "edit_blocked_reason": reason,
        "version": layout_version(order),
        "changed_by": (saved or {}).get("by") if override is _STORED else None,
        "changed_at": (saved or {}).get("at") if override is _STORED else None,
        "sides": sides,
    }


# -------------------------------------------------------------------- requests


def parse_fold_request(
    body: Any, bases: Mapping[str, tuple[Path, Mapping[str, Any]]]
) -> FoldSpec:
    """Тело ``{type, count, axis, lines_mm, back_mirrored}`` → ``FoldSpec``.

    ``lines_mm`` проверяются по длине обреза лица вдоль оси (по сайдкару базы
    лица, без неё — первой стороны). ``FoldLayoutError`` 422 с текстом по-русски.
    """
    if not isinstance(body, Mapping):
        raise FoldLayoutError(422, "invalid_fold", "Неверные параметры сгиба: ожидается JSON-объект.")
    fold_type = body.get("type")
    if not isinstance(fold_type, str) or not fold_type:
        raise FoldLayoutError(422, "invalid_fold", "Выберите тип сгиба.")
    count = body.get("count")
    if fold_type in {"half-fold", "gate-fold"}:
        count = 1 if fold_type == "half-fold" else 2
    elif isinstance(count, bool) or not isinstance(count, (int, float)) or int(count) != count:
        raise FoldLayoutError(
            422, "invalid_fold", f"Число сгибов должно быть целым от 1 до {MAX_FOLD_COUNT}."
        )
    axis = body.get("axis")
    lines = body.get("lines_mm")
    if lines is not None and (
        not isinstance(lines, (list, tuple))
        or any(isinstance(item, bool) or not isinstance(item, (int, float)) for item in lines)
    ):
        raise FoldLayoutError(422, "invalid_fold", "Позиции линий сгиба должны быть числами в мм.")
    mirrored = body.get("back_mirrored", True)
    if not isinstance(mirrored, bool):
        raise FoldLayoutError(422, "invalid_fold", "«Зеркально на обороте» должно быть да или нет.")
    try:
        spec = FoldSpec(
            fold_type=fold_type,
            count=int(count),
            axis=axis if axis is None else str(axis),
            lines_mm=None,
            back_mirrored=mirrored,
        )
    except ValueError as exc:
        raise FoldLayoutError(422, "invalid_fold", str(exc)) from exc
    if lines is None:
        return spec
    entry = bases.get("face") or next(iter(bases.values()), None)
    if entry is None:
        raise FoldLayoutError(409, "fold_not_editable", NO_BASE_MESSAGE)
    meta = entry[1]
    sheet = _float_pair(meta.get("sheet_mm"))
    if sheet is None:
        raise FoldLayoutError(409, "fold_not_editable", NO_BASE_MESSAGE)
    trim = _float_pair(meta.get("trim_mm")) if meta.get("trim_mm") else None
    layout = sheet_layout(sheet, trim, spec, str(meta.get("side") or "face"))
    box = layout.trim_box_mm
    span = box[2] - box[0] if layout.axis == "width" else box[3] - box[1]
    try:
        validated = validate_lines_mm(lines, spec.line_count, span)
    except ValueError as exc:
        raise FoldLayoutError(422, "invalid_fold", str(exc)) from exc
    return FoldSpec(spec.fold_type, spec.count, spec.axis, validated, spec.back_mirrored)


def make_override(spec: FoldSpec, *, by: str, version: int, session: str | None = None) -> dict[str, Any]:
    value: dict[str, Any] = {
        **spec.to_dict(),
        "by": by,
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "version": int(version),
    }
    if session:
        value["session"] = session
    return value


def override_summary(order: Mapping[str, Any], override: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Раскладка для события и журнала: тип, число, ось, линии, зеркало, подпись."""
    if not override:
        return None
    overlay = fold_overlay(order.get("postpress"), override) or {}
    fold = postpress_fold(order.get("postpress")) or {}
    fold_type = str(overlay.get("type") or "unknown")
    count = int(overlay.get("count") or 0)
    operation = "Биг" if fold_type == "crease" else str(fold.get("operation") or "Сгиб")
    return {
        "type": fold_type,
        "count": count,
        "axis": override.get("axis"),
        "lines_mm": list(override["lines_mm"]) if override.get("lines_mm") else None,
        "back_mirrored": bool(override.get("back_mirrored", True)),
        "label": fold_label(fold_type, count, operation, fold.get("label")),
        "by": override.get("by"),
        "at": override.get("at"),
        "version": override.get("version"),
    }


def auto_summary(order: Mapping[str, Any]) -> dict[str, Any] | None:
    """Автоматическая раскладка (без правки) для ``before``/``after`` события."""
    overlay = fold_overlay(order.get("postpress"))
    if overlay is None:
        return None
    fold = postpress_fold(order.get("postpress")) or {}
    operation = "Биг" if overlay["type"] == "crease" else str(fold.get("operation") or "Сгиб")
    return {
        "type": overlay["type"],
        "count": overlay["count"],
        "axis": None,
        "lines_mm": None,
        "back_mirrored": True,
        "label": fold_label(overlay["type"], overlay["count"], operation, fold.get("label")),
        "auto": True,
    }


# --------------------------------------------------------------------- re-draw


def rebake_order_previews(
    order: Mapping[str, Any],
    override: Mapping[str, Any] | None,
    *,
    input_root: Path | None = None,
    rebake: Callable[..., bool] = rebake_fold_preview,
) -> list[Path]:
    """Перерисовать из баз все превью заказа с раскладкой ``override`` (``None`` — авто).

    Возвращает перерисованные превью. Сторона и обрез каждой картинки — из её
    сайдкара. Исключение перерисовки пробрасывается (вызывающий откатывает).
    """
    overlay = fold_overlay(order.get("postpress"), override)
    redrawn: list[Path] = []
    for raw in all_preview_paths(order):
        path = Path(raw)
        if not _inside(path, input_root) or read_base(path) is None:
            continue
        if rebake(path, overlay):
            redrawn.append(path)
    return redrawn


def render_pdf_fold_previews(
    pdf_path: Path,
    targets: Sequence[Path],
    overlay: Mapping[str, Any],
    *,
    longest_pt: float,
    safe_zone_mm: float = 4.0,
) -> list[Path]:
    """Превью страниц PDF с разметкой сгиба и базой (ревизия PDF, сборка при печати).

    Страницы рендерятся callas в разрешении детального превью, затем
    ``generate_preview`` рисует миниатюру, детальное превью и базу редактора.
    """
    from core.inspector import inspect_file
    from core.preview_cache import full_preview_cache_path
    from core.preview_generator import PREVIEW_FULL_MAX_PIXELS, generate_preview
    from core.share_tempdir import share_temp_dir
    from services.callas.renderer import dpi_for_longest_side, render_pdf_to_pngs

    if not targets:
        return []
    dpi = dpi_for_longest_side(longest_pt, longest_pt, PREVIEW_FULL_MAX_PIXELS)
    first = Path(targets[0])
    first.parent.mkdir(parents=True, exist_ok=True)
    with share_temp_dir(prefix=".fold-render-", dir=first.parent) as temp:
        raws = [Path(temp) / f"raw-{index}.png" for index in range(1, len(targets) + 1)]
        render_pdf_to_pngs(pdf_path, dpi, raws)
        for number, (raw, target) in enumerate(zip(raws, targets), start=1):
            meta = inspect_file(str(raw))
            generate_preview(
                input_path=str(raw),
                output_preview_path=str(target),
                dpi=meta.dpi or float(dpi),
                w_px=meta.width_px,
                h_px=meta.height_px,
                safe_zone_mm=safe_zone_mm,
                bleed_mm=1.0,
                fold_overlay=page_overlay(overlay, number),
                full_preview_path=str(full_preview_cache_path(Path(target))),
            )
    return [Path(target) for target in targets]


# --------------------------------------------------------------------- service


ResolveOrder = Callable[[str, str], tuple[dict[str, Any], dict[str, Any], Path]]


class FoldLayoutService:
    """Сохранение и сброс раскладки сгиба: проверка, перерисовка, событие.

    ``coordinator`` — ``RunCoordinator`` (``order_in_progress``,
    ``apply_fold_override``); ``guard(run_id, order)`` — контекст захвата заказа
    (``OrderWorkflowService.order_guard``), чтобы печать/возврат не шли во время
    перерисовки; ``public_order(run, order)`` — DTO заказа для ответа и события.
    """

    def __init__(
        self,
        coordinator: Any,
        *,
        guard: Callable[[str, dict[str, Any]], Any] | None = None,
        public_order: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]] | None = None,
        rebake: Callable[..., bool] = rebake_fold_preview,
    ) -> None:
        self.coordinator = coordinator
        self.guard = guard
        self.public_order = public_order or (lambda _run, order: deepcopy(order))
        self.rebake = rebake

    # -- helpers

    def _in_progress(self, run_id: str, order: Mapping[str, Any]) -> bool:
        probe = getattr(self.coordinator, "order_in_progress", None)
        ref = str(order.get("aggregate_id") or order.get("order_id") or "")
        return bool(probe is not None and ref and probe(run_id, ref))

    def check_editable(
        self, run: Mapping[str, Any], order: Mapping[str, Any], input_root: Path
    ) -> dict[str, tuple[Path, dict[str, Any]]]:
        """Базы сторон, если правка разрешена; иначе ``FoldLayoutError`` 409."""
        if postpress_fold(order.get("postpress")) is None:
            raise FoldLayoutError(409, "fold_not_editable", NO_FOLD_MESSAGE)
        reason = edit_block_reason(
            order,
            run_status=str(run.get("status") or ""),
            in_progress=self._in_progress(str(run["id"]), order),
        )
        if reason:
            raise FoldLayoutError(409, "fold_not_editable", reason)
        bases = side_bases(order, input_root)
        if not bases:
            raise FoldLayoutError(409, "fold_not_editable", NO_BASE_MESSAGE)
        return bases

    @contextmanager
    def _claimed(self, run_id: str, order: dict[str, Any]) -> Iterator[None]:
        if self.guard is None:
            yield
            return
        try:
            context = self.guard(run_id, order)
        except Exception as exc:  # noqa: BLE001
            raise FoldLayoutError(409, "order_busy", BUSY_MESSAGE) from exc
        try:
            context.__enter__()
        except Exception as exc:  # noqa: BLE001 — занят печатью/возвратом/исправлением
            raise FoldLayoutError(409, "order_busy", str(exc) or BUSY_MESSAGE) from exc
        try:
            yield
        except BaseException as exc:
            if not context.__exit__(type(exc), exc, exc.__traceback__):
                raise
        else:
            context.__exit__(None, None, None)

    # -- operations

    def preview(
        self, run: dict[str, Any], order: dict[str, Any], input_root: Path, body: Any
    ) -> dict[str, Any]:
        """Раскладка по телу запроса без сохранения (``source: operator``)."""
        bases = self.check_editable(run, order, input_root)
        spec = parse_fold_request(body, bases)
        layout = build_fold_layout(
            order,
            run_id=str(run["id"]),
            run_status=str(run.get("status") or ""),
            input_root=input_root,
            override=spec.to_dict(),
        )
        return {"fold_layout": layout}

    def save(
        self,
        run: dict[str, Any],
        order: dict[str, Any],
        input_root: Path,
        body: Any,
        *,
        by: str = OPERATOR_NAME,
        session: str | None = None,
    ) -> dict[str, Any]:
        bases = self.check_editable(run, order, input_root)
        spec = parse_fold_request(body, bases)
        return self._change(run, order, input_root, spec=spec, by=by, session=session)

    def reset(self, run: dict[str, Any], order: dict[str, Any], input_root: Path) -> dict[str, Any]:
        self.check_editable(run, order, input_root)
        return self._change(run, order, input_root, spec=None, by=OPERATOR_NAME, session=None)

    def _change(
        self,
        run: dict[str, Any],
        order: dict[str, Any],
        input_root: Path,
        *,
        spec: FoldSpec | None,
        by: str,
        session: str | None,
    ) -> dict[str, Any]:
        run_id = str(run["id"])
        with self._claimed(run_id, order):
            run, order = self._fresh(run_id, order)
            # Статус мог измениться, пока ждали захват.
            self.check_editable(run, order, input_root)
            previous = stored_override(order)
            version = int(layout_version(order)) + 1
            override = (
                make_override(spec, by=by, version=version, session=session) if spec else None
            )
            try:
                self.rebake_previews(order, override, input_root)
            except Exception as exc:
                logger.exception(
                    "fold_layout.rebake_failed run_id=%s order_id=%s", run_id, order.get("order_id")
                )
                try:
                    self.rebake_previews(order, previous, input_root)
                except Exception:  # noqa: BLE001 — откат по возможности
                    logger.exception("fold_layout.rebake_restore_failed run_id=%s", run_id)
                raise FoldLayoutError(
                    500,
                    "fold_rebake_failed",
                    f"Не удалось перерисовать превью со сгибом: {exc}. Раскладка не сохранена.",
                ) from exc
            before = override_summary(order, previous) or auto_summary(order)
            after_order = {**order, FOLD_OVERRIDE_KEY: override}
            after = override_summary(after_order, override) or auto_summary(order)
            details = {
                "action": "saved" if override else "reset",
                "before": before,
                "after": after,
            }

            def event_order(stored: dict[str, Any]) -> dict[str, Any]:
                return self.public_order(run, stored)

            try:
                stored = self.coordinator.apply_fold_override(
                    run_id,
                    str(order.get("aggregate_id") or order.get("order_id")),
                    override=override,
                    version=version,
                    details=details,
                    event_order=event_order,
                )
            except Exception:
                try:
                    self.rebake_previews(order, previous, input_root)
                except Exception:  # noqa: BLE001
                    logger.exception("fold_layout.rebake_restore_failed run_id=%s", run_id)
                raise
            logger.info(
                "fold_layout.%s run_id=%s order_id=%s version=%s type=%s axis=%s",
                details["action"], run_id, order.get("order_id"), version,
                (override or {}).get("type"), (override or {}).get("axis"),
            )
            return {"order": self.public_order(run, stored)}

    def _fresh(self, run_id: str, order: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        getter = getattr(self.coordinator, "get_run", None)
        if getter is None:
            return {"id": run_id}, order
        run = getter(run_id)
        ref = str(order.get("aggregate_id") or "")
        for key, value in (run.get("orders") or {}).items():
            if str(value.get("aggregate_id") or key) == ref or (
                not ref and str(value.get("order_id")) == str(order.get("order_id"))
            ):
                return run, value
        raise FoldLayoutError(404, "order_not_found", "Заказ не найден.")

    def rebake_previews(
        self, order: Mapping[str, Any], override: Mapping[str, Any] | None, input_root: Path
    ) -> list[Path]:
        return rebake_order_previews(order, override, input_root=input_root, rebake=self.rebake)
