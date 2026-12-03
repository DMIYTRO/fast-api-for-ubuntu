"""Итог запроса «В печать»: сколько заказов отправлено и сколько PDF легло в ``PDF/Print``.

Каждый заказ, принятый в печать, обязан появиться в Print: ``FileLifecycle.accept_for_print``
проверяет PDF сразу после переноса (иначе откат и ошибка), а здесь оператору показывается
сводка запроса — запрошено N, отправлено, в Print, не отправлено и почему. Заказ, чей PDF
не подтверждён в Print, попадает в ``missing``: интерфейс показывает его как ошибку.

Проверка делается в момент переноса (``print_verified`` в итоге заказа), а не в конце
запроса: дальше по цепочке PDF забирают из Print через несколько минут, и длинный запрос
со сборками иначе выглядел бы потерей.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .pdf_routing import PRINT_FOLDER


def pdf_in_print(path: Any) -> bool:
    """PDF лежит в папке ``PDF/Print`` (а не в статусной папке) и существует."""
    if not path:
        return False
    target = Path(str(path))
    return target.parent.name == PRINT_FOLDER and target.parent.parent.name == "PDF" and target.is_file()


def kit_incomplete_message(info: Mapping[str, Any]) -> str:
    """Почему заказ комплекта не отправлен в печать: ожидается N, есть M, чего не хватает."""
    missing = [str(item) for item in info.get("missing_ids") or []]
    unselected = [str(item) for item in info.get("unselected_ids") or []]
    size = int(info.get("size") or 0)
    present = info.get("present")
    present = max(size - len(missing), 0) if present is None else int(present)
    parts = [f"Комплект {info.get('main_id')} не отправлен в печать: ожидается {size}, в проверке {present}."]
    if missing:
        parts.append(f"Нет файлов заказов {', '.join(missing)} — найдите их и проверьте вместе с комплектом.")
    if unselected:
        parts.append(f"Не выбраны заказы {', '.join(unselected)} — отправляйте комплект целиком.")
    parts.append("Sborka при печати главного заказа отмечает проведённым весь комплект.")
    return " ".join(parts)


def print_summary(
    order_ids: Sequence[str], items: Iterable[Mapping[str, Any]]
) -> dict[str, Any]:
    sent: list[str] = []
    in_print: list[str] = []
    missing: list[str] = []
    already: list[str] = []
    not_sent: list[dict[str, Any]] = []
    for item in items:
        order_id = str(item.get("order_id") or "")
        status = item.get("status")
        if status == "prepared" and item.get("idempotent"):
            already.append(order_id)
        elif status == "prepared":
            sent.append(order_id)
            (in_print if item.get("print_verified") else missing).append(order_id)
        else:
            not_sent.append({
                "order_id": order_id,
                "status": status,
                "code": item.get("code"),
                "message": item.get("message"),
            })
    return {
        "requested": len(order_ids),
        "sent": len(sent),
        "in_print": len(in_print),
        "missing": missing,
        "already_sent": already,
        "not_sent": not_sent,
    }
