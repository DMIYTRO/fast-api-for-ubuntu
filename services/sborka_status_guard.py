"""Проверка статуса заказа в Sborka перед «В печать» и «Вернуть на доработку».

Повторный ``toprepress`` или ``touser`` меняет заказу статус в Sborka, даже если заказ
уже напечатан, отправлен клиенту или передан в препресс раньше (файл пришёл ещё раз,
заказ проверен в двух запусках, ответ Sborka потерялся). Поэтому перед каждым запросом,
который меняет статус, Image Magic одним пакетным ``orderinfo`` читает текущий
``status`` заказа и отправляет запрос, только если заказ ещё ждёт препресса.

Коды статусов Sborka в ``orderinfo`` приходят только числом. Значения ниже выведены
17.12.2026 из истории 7 078 заказов, отправленных в печать или возвращённых с 01.12, и
3 760 подряд идущих свежих номеров (26405000–26408759):

* ``1`` — у всех заказов с файлом в ``ORDER/Auto`` и у вернувшихся после доработки;
* ``3`` — сразу после ``toprepress`` (ответ «статус … змінений на перевірений, в препресі»);
* ``5``, ``6``, ``8`` — через несколько часов после печати; ``10`` — через сутки;
  ``12`` — почти у всех напечатанных за 1–14.12;
* ``2`` — сразу после ``touser`` («возвращен пользователю на доработку»);
* ``14`` — отменён клиентом (``services/sborka_cancel.py``);
* ``13`` — заказы без макета (имя файла — шаблон ``{dateD}_{delivery}…``);
  ``11``, ``18`` — плоттерные заказы (плёнка, оракал), к нам не приходят.

Разрешены только ``allowed_statuses`` (по умолчанию ``{"1"}``), так что незнакомый код
тоже блокирует: лучше спросить, чем напечатать дважды. Подзаказ комплекта отдельной записи
в ``orderinfo`` не имеет, его статус берётся из ``sets_array`` главного заказа, поэтому в
тот же запрос добавляются известный и угаданный по имени файла главный заказ. Заказ,
которого Sborka не знает совсем, пропускается (решит сам ``toprepress``/``touser``), а
если Sborka не ответила, заказ не отправляется: без статуса нельзя исключить повтор.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger("image_magic.sborka_status_guard")

#: Статусы, из которых заказ можно отправить в печать или вернуть.
DEFAULT_ALLOWED_STATUSES = frozenset({"1"})

#: Что означает код (для сообщения оператору), «в Sborka заказ уже <…>».
SBORKA_STATUS_LABELS: dict[str, str] = {
    "1": "ждёт проверки препресса",
    "2": "возвращён клиенту на доработку",
    "3": "проверен и передан в препресс",
    "5": "в производстве",
    "6": "в производстве",
    "8": "в производстве",
    "10": "напечатан",
    "12": "выполнен",
    "13": "без макета (не оформлен)",
    "14": "отменён клиентом",
}

BLOCKED_CODE = "sborka_status_blocked"
UNAVAILABLE_CODE = "sborka_status_unavailable"

_ACTION_TITLES = {
    "print": "в печать не отправлен",
    "reject": "на доработку не возвращён",
}


def statuses_from_order_info(records: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """``{номер заказа: статус}`` по записям ``orderinfo``, подзаказы — из ``sets_array``.

    Собственная запись заказа важнее строки в ``sets_array`` другого заказа.
    """
    own: dict[str, str] = {}
    nested: dict[str, str] = {}
    for record in records:
        if not isinstance(record, Mapping):
            continue
        order_id = str(record.get("id") or "").strip()
        status = str(record.get("status") or "").strip()
        if order_id and status:
            own[order_id] = status
        for member in record.get("sets_array") or []:
            if not isinstance(member, Mapping):
                continue
            member_id = str(member.get("id") or "").strip()
            member_status = str(member.get("status") or "").strip()
            if member_id and member_status:
                nested.setdefault(member_id, member_status)
    return {**nested, **own}


def status_label(status: str) -> str | None:
    return SBORKA_STATUS_LABELS.get(str(status))


def blocked_message(
    action: str,
    status: str,
    allowed: Iterable[str] = DEFAULT_ALLOWED_STATUSES,
    *,
    kit_main_id: str | None = None,
) -> str:
    """Почему заказ не отправлен: статус в Sborka и из какого статуса отправлять можно."""
    title = _ACTION_TITLES.get(action, "действие не выполнено")
    label = status_label(status)
    subject = (
        f"главный заказ комплекта {kit_main_id} в Sborka" if kit_main_id else "в Sborka заказ"
    )
    state = f"уже {label} (статус {status})" if label else f"в статусе {status}"
    allowed_text = ", ".join(
        f"{code} «{status_label(code)}»" if status_label(code) else code
        for code in sorted(allowed, key=lambda value: (len(value), value))
    )
    return (
        f"Заказ {title}: {subject} {state}. Повторный запрос сменил бы ему статус в Sborka. "
        f"Отправлять можно только из статуса {allowed_text}; если заказ всё же нужно "
        "отправить, сначала исправьте статус в Sborka."
    )


def unavailable_message(action: str, reason: str) -> str:
    title = _ACTION_TITLES.get(action, "действие не выполнено")
    return (
        f"Заказ {title}: не удалось проверить его статус в Sborka ({reason}). "
        "Без статуса нельзя исключить повторную отправку — повторите позже."
    )


@dataclass(frozen=True)
class StatusCheck:
    """Что проверить: заказ и номера, которые помогают найти его статус (главный комплекта)."""

    key: str
    order_id: str
    lookup_ids: tuple[str, ...] = ()


class SborkaStatusGuard:
    """Пакетная проверка статусов Sborka перед запросами, меняющими статус заказа."""

    def __init__(
        self,
        fetcher: Callable[[Sequence[str]], list[dict[str, Any]]],
        *,
        allowed_statuses: Iterable[str] = DEFAULT_ALLOWED_STATUSES,
        retries: int = 1,
        retry_pause_seconds: float = 1.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.fetcher = fetcher
        self.allowed_statuses = frozenset(
            str(item).strip() for item in allowed_statuses if str(item).strip()
        ) or DEFAULT_ALLOWED_STATUSES
        self.retries = max(0, int(retries))
        self.retry_pause_seconds = max(0.0, float(retry_pause_seconds))
        self._sleep = sleep

    def _fetch(self, order_ids: Sequence[str]) -> list[dict[str, Any]]:
        attempt = 0
        while True:
            try:
                return list(self.fetcher(order_ids))
            except Exception:
                if attempt >= self.retries:
                    raise
                attempt += 1
                self._sleep(self.retry_pause_seconds)

    def refusals(
        self, action: str, checks: Sequence[StatusCheck]
    ) -> dict[str, dict[str, Any]]:
        """``{key: отказ}`` для заказов, которые нельзя отправлять; остальных в ответе нет.

        Отказ — готовый элемент ответа действия: ``status: rejected``, ``code``,
        ``message``, ``sborka_status`` (``None``, если Sborka не ответила).
        """
        checks = [check for check in checks if str(check.order_id).strip()]
        if not checks:
            return {}
        requested: list[str] = []
        for check in checks:
            for order_id in (check.order_id, *check.lookup_ids):
                order_id = str(order_id).strip()
                if order_id and order_id.isdigit() and order_id not in requested:
                    requested.append(order_id)
        if not requested:
            return {}
        started = time.monotonic()
        try:
            statuses = statuses_from_order_info(self._fetch(requested))
        except Exception as exc:
            reason = str(exc) or type(exc).__name__
            logger.warning(
                "sborka_status.unavailable action=%s orders=%s error=%s",
                action, ",".join(check.order_id for check in checks), reason,
            )
            return {
                check.key: {
                    "order_id": check.order_id,
                    "status": "rejected",
                    "code": UNAVAILABLE_CODE,
                    "message": unavailable_message(action, reason),
                    "sborka_status": None,
                }
                for check in checks
            }
        result: dict[str, dict[str, Any]] = {}
        missing: list[str] = []
        for check in checks:
            status = statuses.get(str(check.order_id))
            if status is None:
                missing.append(check.order_id)
                continue
            if status in self.allowed_statuses:
                continue
            result[check.key] = {
                "order_id": check.order_id,
                "status": "rejected",
                "code": BLOCKED_CODE,
                "message": blocked_message(action, status, self.allowed_statuses),
                "sborka_status": status,
                "sborka_status_label": status_label(status),
            }
        logger.info(
            "sborka_status.checked action=%s orders=%s blocked=%s not_found=%s elapsed=%.2fs",
            action, len(checks),
            ",".join(f"{item['order_id']}:{item['sborka_status']}" for item in result.values()) or "-",
            ",".join(missing) or "-",
            time.monotonic() - started,
        )
        return result


def kit_member_refusal(
    action: str, order_id: str, main_refusal: Mapping[str, Any], main_id: str,
    allowed: Iterable[str] = DEFAULT_ALLOWED_STATUSES,
) -> dict[str, Any]:
    """Отказ подзаказа комплекта, если запрос главного заказа заблокирован статусом Sborka."""
    status = main_refusal.get("sborka_status")
    message = (
        blocked_message(action, str(status), allowed, kit_main_id=main_id)
        if status is not None
        else str(main_refusal.get("message") or "")
    )
    return {
        "order_id": order_id,
        "status": "rejected",
        "code": main_refusal.get("code") or BLOCKED_CODE,
        "message": message,
        "sborka_status": status,
        **(
            {"sborka_status_label": main_refusal.get("sborka_status_label")}
            if main_refusal.get("sborka_status_label") else {}
        ),
        "kit_main_id": main_id,
    }
