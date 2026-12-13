"""Головная карточка комплекта: сводки комплектов запуска, сортировка и страница заказов.

Комплект (``services/order_kits.py``) показывается одной карточкой, если в запуске есть
не меньше двух его заказов. Здесь — чистые функции над «лёгкими» заказами
(``order_summary``: aggregate_id, order_id, customer_id, status, kit, files) и
составом комплектов ``KitResolver.for_run``; транспорт — ``server/kit_routes.py``.
"""

from __future__ import annotations

from typing import Any, Callable, Iterable, Mapping, Sequence

from .domain import is_pending_order_status

#: Заказы, переданные оператором в печать/на доработку: не «активные».
HANDED_OFF_STATUSES = frozenset({"accepted_for_print", "returned_for_rework"})
ERROR_STATUSES = frozenset({"error", "failed", "technical_error"})
PASSED_STATUSES = frozenset({"passed", "completed"})
#: Статусы, у которых уверенные подсказки возврата отмечаются сами (как ``PRESELECT_STATUSES``
#: в ``frontend/src/stores/returnDrafts.js``).
PRESELECT_BUCKETS = frozenset({"error", "warning"})
_CONFIDENCE_RANK = {"high": 0, "medium": 1, "low": 2}
#: Ключи ``counts`` сводки комплекта.
COUNT_KEYS = (
    "error", "warning", "passed", "waiting_confirmation", "processing",
    "cancelled", "accepted_for_print", "returned_for_rework",
)
KIT_PAGE_FILTERS = frozenset({"all", "error", "warning"})


def status_bucket(status: Any) -> str:
    """Статус заказа → ключ ``counts`` (``error``/``passed``/… ; прочее — ``processing``)."""
    value = str(status or "")
    if value in ERROR_STATUSES:
        return "error"
    if value in PASSED_STATUSES:
        return "passed"
    if value in {"warning", "waiting_confirmation", "cancelled", *HANDED_OFF_STATUSES}:
        return value
    return "processing"


#: Чем меньше — тем хуже (выше в списке).
_BUCKET_RANK = {
    "error": 0,
    "waiting_confirmation": 1,
    "warning": 2,
    "processing": 3,
    "passed": 4,
    "cancelled": 5,
    "returned_for_rework": 6,
    "accepted_for_print": 7,
}


def member_rank(status: Any) -> int:
    """Порядок строк комплекта: ошибки → ждут подтверждения → предупреждения → остальные."""
    bucket = status_bucket(status)
    if bucket == "error":
        return 0
    if bucket == "waiting_confirmation":
        return 1
    if bucket == "warning":
        return 2
    return 3


#: Не «активные» заказы: отданы оператором или отменены клиентом в Sborka (у отменённого
#: нет карточки — заказ 26331792, 04.12: комплект из трёх отменённых показывался головой).
INACTIVE_STATUSES = HANDED_OFF_STATUSES | {"cancelled"}


def is_active(order: Mapping[str, Any]) -> bool:
    return str(order.get("status") or "") not in INACTIVE_STATUSES


def aggregate_id_of(key: Any, order: Mapping[str, Any]) -> str:
    return str(order.get("aggregate_id") or key)


def order_summary(key: Any, order: Mapping[str, Any]) -> dict[str, Any]:
    """Лёгкий вид заказа для сводок (без PitStop, превью и прочего)."""
    files = []
    for item in order.get("files") or []:
        parsed = item.get("parsed") if isinstance(item.get("parsed"), Mapping) else None
        files.append({
            "name": item.get("name"),
            "path": item.get("path"),
            "parsed": dict(parsed) if parsed else None,
        })
    return {
        "aggregate_id": aggregate_id_of(key, order),
        "order_id": str(order.get("order_id") or order.get("id") or ""),
        "customer_id": order.get("customer_id"),
        "status": order.get("status"),
        "kit": dict(order["kit"]) if isinstance(order.get("kit"), Mapping) else None,
        "files": files,
        "return_suggestions": suggestions_of(order),
    }


def suggestions_of(order: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Подсказки причин возврата заказа (``return_suggestions`` DTO), только записи с текстом."""
    value = order.get("return_suggestions")
    if not isinstance(value, list):
        return []
    return [
        dict(item) for item in value
        if isinstance(item, Mapping) and isinstance(item.get("text"), str) and item["text"].strip()
    ]


def summaries_from_run(run: Mapping[str, Any]) -> list[dict[str, Any]]:
    orders = run.get("orders") or {}
    entries = orders.items() if isinstance(orders, Mapping) else enumerate(orders)
    return [order_summary(key, order) for key, order in entries]


def _format_mm(value: Any) -> str | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    return str(int(number)) if number.is_integer() else f"{number:g}"


def order_format(order: Mapping[str, Any]) -> str | None:
    """Формат из имени первого файла: «90x50»; ``None`` — неизвестен."""
    for item in order.get("files") or []:
        parsed = item.get("parsed") if isinstance(item, Mapping) else None
        if not isinstance(parsed, Mapping):
            continue
        width, height = _format_mm(parsed.get("width_mm")), _format_mm(parsed.get("height_mm"))
        if width and height:
            return f"{width}x{height}"
    return None


def _position(order: Mapping[str, Any], kits: Mapping[str, Mapping[str, Any]]) -> int:
    kit = kits.get(str(order.get("order_id") or ""))
    try:
        return int((kit or {}).get("position") or 0)
    except (TypeError, ValueError):
        return 0


def _members_by_kit(
    orders: Iterable[Mapping[str, Any]], kits: Mapping[str, Mapping[str, Any]],
) -> dict[str, list[Mapping[str, Any]]]:
    grouped: dict[str, list[Mapping[str, Any]]] = {}
    for order in orders:
        kit = kits.get(str(order.get("order_id") or ""))
        if not kit or not kit.get("main_id"):
            continue
        grouped.setdefault(str(kit["main_id"]), []).append(order)
    return grouped


def return_head(
    main_id: str, members: Sequence[Mapping[str, Any]], kits: Mapping[str, Mapping[str, Any]],
) -> Mapping[str, Any] | None:
    """Заказ, комментарий которого уйдёт в Sborka при возврате комплекта.

    Возврат комплекта отправляется в Sborka один раз — через главный заказ; если главного
    нет среди активных заказов запуска, первым (по позиции) идёт другой заказ комплекта
    и уходит под номером главного (``kit_send_as``). Так же упорядочивает возврат
    интерфейс (``rejectGroups`` в ``frontend/src/stores/checks.js``).
    """
    active = [order for order in members if is_active(order)]
    main = next((order for order in active if str(order.get("order_id")) == str(main_id)), None)
    if main is not None:
        return main
    ordered = sorted(active, key=lambda order: (_position(order, kits), str(order.get("order_id"))))
    return ordered[0] if ordered else None


def kit_return_suggestions(
    members: Sequence[Mapping[str, Any]], kits: Mapping[str, Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Подсказки причин возврата всего комплекта: объединение подсказок его активных заказов.

    Одна запись на текст; ``order_ids`` — заказы, у которых она найдена, ``evidence`` —
    первое доказательство с номером заказа, ``confidence`` — лучшая из найденных,
    ``preselect`` — если подсказка отмечается сама хотя бы у одного красного или жёлтого
    заказа (как у одиночного заказа). Порядок — по уверенности, затем по позиции заказа
    и порядку правил внутри заказа.
    """
    ordered = sorted(
        (order for order in members if is_active(order)),
        key=lambda order: (_position(order, kits), str(order.get("order_id"))),
    )
    merged: dict[str, dict[str, Any]] = {}
    for order in ordered:
        order_id = str(order.get("order_id") or "")
        preselectable = status_bucket(order.get("status")) in PRESELECT_BUCKETS
        for item in suggestions_of(order):
            text = item["text"]
            entry = merged.get(text)
            if entry is None:
                evidence = str(item.get("evidence") or "").strip()
                entry = merged[text] = {
                    "text": text,
                    "category": item.get("category"),
                    "signal": item.get("signal"),
                    "confidence": item.get("confidence"),
                    "preselect": False,
                    "evidence": f"№ {order_id}: {evidence}" if evidence and order_id else evidence,
                    "order_ids": [],
                }
            elif _CONFIDENCE_RANK.get(str(item.get("confidence")), 3) < _CONFIDENCE_RANK.get(
                str(entry.get("confidence")), 3
            ):
                entry["confidence"] = item.get("confidence")
            if order_id and order_id not in entry["order_ids"]:
                entry["order_ids"].append(order_id)
            if preselectable and item.get("preselect") is True:
                entry["preselect"] = True
    values = list(merged.values())
    values.sort(key=lambda entry: _CONFIDENCE_RANK.get(str(entry.get("confidence")), 3))
    return values


def _kit_summary(
    main_id: str, members: Sequence[Mapping[str, Any]], kits: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    ordered = sorted(members, key=lambda order: (_position(order, kits), str(order.get("order_id"))))
    kit = next(
        (kits[str(order.get("order_id"))] for order in ordered if str(order.get("order_id")) in kits),
        {},
    )
    member_ids = [str(item) for item in kit.get("member_ids") or [main_id]]
    present_ids = {str(order.get("order_id")) for order in members}
    size = int(kit.get("size") or len(member_ids))
    present = len(present_ids & set(member_ids)) if member_ids else len(present_ids)
    counts = {key: 0 for key in COUNT_KEYS}
    for order in members:
        counts[status_bucket(order.get("status"))] += 1
    active = [order for order in members if is_active(order)]
    pool = active or members
    worst = min((status_bucket(order.get("status")) for order in pool), key=_BUCKET_RANK.__getitem__)
    main = next((order for order in ordered if str(order.get("order_id")) == main_id), None)
    head = main or (ordered[0] if ordered else {})
    head_order = return_head(main_id, members, kits)
    return {
        "main_id": main_id,
        "size": size,
        "present": present,
        "incomplete": present < size,
        "missing_ids": [item for item in member_ids if item not in present_ids],
        "customer_id": head.get("customer_id"),
        "format": next((value for value in map(order_format, ordered) if value), None),
        "status": worst,
        "counts": counts,
        "active": len(active),
        "return_suggestions": kit_return_suggestions(members, kits),
        "return_head_id": (str(head_order.get("aggregate_id") or "") or None) if head_order else None,
    }


def build_kit_groups(
    orders: Iterable[Mapping[str, Any]],
    kits: Mapping[str, Mapping[str, Any]],
    *,
    active_only: bool = True,
    settled_only: bool = False,
) -> dict[str, Any]:
    """Сводки комплектов запуска и заказы, ушедшие в их карточки.

    Группа — комплект, у которого в запуске ≥ 2 заказов; ``active_only`` убирает
    комплекты без активных заказов. Порядок: с ошибками, с предупреждениями, по номеру.
    ``settled_only`` (идёт проверка): комплект показывается сразу, как только известен
    с ≥ 2 заказами; у сводки ``pending`` — число заказов в обработке, ``status``/``counts``
    — только по обработанным; ``pending_kits`` — комплектов с такими заказами.
    """
    result: list[dict[str, Any]] = []
    grouped_ids: list[str] = []
    pending_kits = 0
    for main_id, members in _members_by_kit(orders, kits).items():
        if len(members) < 2:
            continue
        summary = _kit_summary(main_id, members, kits)
        if active_only and not summary["active"]:
            continue
        grouped_ids.extend(str(order.get("aggregate_id")) for order in members)
        if settled_only:
            pending = [order for order in members if is_pending_order_status(order.get("status"))]
            summary["pending"] = len(pending)
            if pending:
                pending_kits += 1
                settled = [order for order in members if not is_pending_order_status(order.get("status"))]
                # Статус и счётчики — только по обработанным заказам; заказы в обработке —
                # в ``pending`` (значок «в обработке N»).
                counts = {key: 0 for key in COUNT_KEYS}
                for order in settled:
                    counts[status_bucket(order.get("status"))] += 1
                summary["counts"] = counts
                pool = [order for order in settled if is_active(order)] or settled
                summary["status"] = min(
                    (status_bucket(order.get("status")) for order in pool),
                    key=_BUCKET_RANK.__getitem__,
                ) if pool else "processing"
        result.append(summary)

    def order_key(summary: dict[str, Any]) -> tuple[int, int, str]:
        counts = summary["counts"]
        rank = 0 if counts["error"] else 1 if counts["warning"] else 2
        main = summary["main_id"]
        return rank, 0 if main.isdigit() else 1, main.zfill(20)

    result.sort(key=order_key)
    groups: dict[str, Any] = {"kits": result, "grouped_order_ids": grouped_ids}
    if settled_only:
        groups["pending_kits"] = pending_kits
    return groups


def kit_members(
    orders: Iterable[Mapping[str, Any]],
    kits: Mapping[str, Mapping[str, Any]],
    main_id: str,
) -> list[Mapping[str, Any]] | None:
    """Все заказы комплекта ``main_id`` в запуске; ``None`` — комплекта нет (или 1 заказ)."""
    members = _members_by_kit(orders, kits).get(str(main_id))
    if not members or len(members) < 2:
        return None
    return members


def sorted_active_members(
    members: Iterable[Mapping[str, Any]], kits: Mapping[str, Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Лёгкие строки активных заказов комплекта в порядке показа."""
    rows = [
        {
            "aggregate_id": str(order.get("aggregate_id")),
            "order_id": str(order.get("order_id") or ""),
            "position": _position(order, kits),
            "status": order.get("status"),
        }
        for order in members
        if is_active(order)
    ]
    rows.sort(key=lambda row: (member_rank(row["status"]), row["position"], row["order_id"]))
    return rows


def filter_members(rows: Sequence[Mapping[str, Any]], filter_name: str) -> list[Mapping[str, Any]]:
    if filter_name == "error":
        return [row for row in rows if status_bucket(row["status"]) == "error"]
    if filter_name == "warning":
        return [row for row in rows if status_bucket(row["status"]) == "warning"]
    return list(rows)


def page_slice(
    rows: Sequence[Mapping[str, Any]], *, page: int, page_size: int,
) -> tuple[list[Mapping[str, Any]], int, int]:
    """(строки страницы, total, total_pages)."""
    total = len(rows)
    start = (page - 1) * page_size
    return list(rows[start:start + page_size]), total, max(1, (total + page_size - 1) // page_size)


def load_kit_groups(
    summaries: Callable[[], list[dict[str, Any]]],
    run_id: str,
    resolve_kits: Callable[[Mapping[str, Any]], Mapping[str, Mapping[str, Any]]],
    *,
    active_only: bool = True,
    settled_only: bool = False,
) -> tuple[list[dict[str, Any]], Mapping[str, Mapping[str, Any]], dict[str, Any]]:
    """Лёгкие заказы запуска, состав комплектов и ``build_kit_groups`` за один проход."""
    orders = summaries()
    kits = resolve_kits({"id": run_id, "orders": orders})
    return orders, kits, build_kit_groups(
        orders, kits, active_only=active_only, settled_only=settled_only,
    )
