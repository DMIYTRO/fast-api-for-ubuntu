"""Заказы, отменённые в Sborka: распознавание по ``orderinfo`` и удаление исходников.

Отменённый клиентом заказ приходит из ``orderinfo`` со ``status`` = ``"14"`` (сверено
24.11.2026: у всех таких заказов в ``comment_client`` есть «отменен клиентом», у
заказов в других статусах — нет; заказ 26255491). Такой заказ не проверяется: его
исходники удаляются из входной папки, карточка заказа не показывается, в Sborka
ничего не отправляется. Восстановленный в Sborka заказ получает другой статус и проверяется
обычным образом, поэтому решает именно статус, а не текст комментария.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Mapping, Sequence

from processing.models import OrderCheck

logger = logging.getLogger("image_magic.sborka_cancel")

SBORKA_CANCELLED_STATUSES = frozenset({"14"})


def cancelled_orders(
    records_by_id: Mapping[str, Mapping[str, Any]], order_ids: Sequence[str]
) -> dict[str, dict[str, Any]]:
    """``{номер: {"sborka_status": ...}}`` для заказов *order_ids*, отменённых в Sborka."""
    result: dict[str, dict[str, Any]] = {}
    for order_id in order_ids:
        record = records_by_id.get(str(order_id))
        if record is None:
            continue
        status = str(record.get("status") or "").strip()
        if status in SBORKA_CANCELLED_STATUSES:
            result[str(order_id)] = {"sborka_status": status}
    return result


def delete_cancelled_order(order: OrderCheck) -> None:
    """Удалить исходники отменённого заказа из входной папки.

    Результат пишется в ``order.sborka_cancelled`` (``deleted_files``, при сбое
    ``delete_error``); сбой удаления не превращается в исключение — файлы остаются на
    месте и попадут в следующую проверку, где заказ снова будет отброшен.
    """
    info = dict(order.sborka_cancelled or {})
    deleted: list[str] = []
    failures: list[str] = []
    for item in order.files:
        source = Path(item.path)
        try:
            source.unlink()
            deleted.append(source.name)
        except FileNotFoundError:
            continue
        except OSError as exc:
            failures.append(f"{source.name}: {exc}")
    info["deleted_files"] = deleted
    if failures:
        info["delete_error"] = "; ".join(failures)
        logger.warning(
            "order.cancelled_delete_failed order_id=%s error=%s", order.order_id, info["delete_error"]
        )
    else:
        logger.info(
            "order.cancelled_deleted order_id=%s files=%s", order.order_id, ", ".join(deleted)
        )
    order.sborka_cancelled = info
