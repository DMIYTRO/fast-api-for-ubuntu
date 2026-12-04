"""Заказ с битым файлом: исходники уходят из входной папки в ``Troubles/<заказ>/`` при проверке.

Битый файл (``processing/broken_file.py``, заказ 26328948) не собрать, не проверить в
PitStop и не показать на превью; оставленный во входной папке, он проверялся бы в
каждой новой проверке и держал бы таймер «Получить заказ»
(``services/input_folder_state.count_source_files``). Поэтому при проверке все
исходники такого заказа — и битые, и целые (одинокий целый оборот образовал бы при
следующей проверке ложный заказ) — переносятся в ``Troubles/<заказ>/``, ту же папку,
куда их кладёт возврат оператора (``FileLifecycle.return_for_rework``): позже
«Вернуть» для них — перенос на месте. Рядом пишется ``<имя>.error.txt`` с причиной.

Перенос — всё или ничего: при сбое уже перенесённые файлы возвращаются на место, сбой
записывается в ``order.broken_files["move_error"]`` и журнал, исключения нет — файлы
остаются во входной папке, и следующая проверка повторит перенос.
"""

from __future__ import annotations

import filecmp
import logging
import shutil
from pathlib import Path
from typing import Any, Mapping

from processing.broken_file import BROKEN_FILE_MESSAGE
from processing.models import OrderCheck
from services.file_lifecycle import _retry_locked

logger = logging.getLogger("image_magic.broken_files")

TROUBLES_FOLDER = "Troubles"


def order_has_broken_file(order: OrderCheck) -> bool:
    return any(getattr(item, "broken", None) for item in order.files)


def has_broken_files(order: Mapping[str, Any] | None) -> bool:
    """В DTO заказа есть битый файл (``broken_files`` или файл с ``broken``)."""
    if not isinstance(order, Mapping):
        return False
    if order.get("broken_files"):
        return True
    return any(
        isinstance(item, Mapping) and item.get("broken") for item in order.get("files") or ()
    )


def _free_destination(destination: Path) -> Path:
    """``name (2).ext``, ``name (3).ext``… — первое свободное имя рядом."""
    index = 2
    candidate = destination
    while candidate.exists():
        candidate = destination.with_name(f"{destination.stem} ({index}){destination.suffix}")
        index += 1
    return candidate


def _reason_text(name: str, reasons: list[str]) -> str:
    listed = "\n".join(f"- {reason}" for reason in reasons)
    return f"Файл: {name}\nСтатус: НЕ ОБРАБОТАН\nПричины:\n{listed}\n"


def move_broken_order(order: OrderCheck, troubles_dir: Path) -> dict[str, Any]:
    """Перенести все исходники заказа с битым файлом в ``troubles_dir/<заказ>/``.

    Пути ``FileCheck.path`` меняются на новые (DTO файла, скачивание исходника, ZIP и
    возврат находят файлы там). Итог — ``order.broken_files``; исключений нет.
    """
    target_dir = Path(troubles_dir) / str(order.order_id)
    broken_names = [item.path.name for item in order.files if getattr(item, "broken", None)]
    info: dict[str, Any] = {
        "files": [
            {"name": item.path.name, "reason": str((item.broken or {}).get("reason") or BROKEN_FILE_MESSAGE)}
            for item in order.files
            if getattr(item, "broken", None)
        ],
        "moved_to": f"{TROUBLES_FOLDER}/{order.order_id}",
        "moved": False,
        "move_error": None,
    }
    # (FileCheck, исходный путь, новый путь, источник удалён как копия уже лежащего файла)
    done: list[tuple[Any, Path, Path, bool]] = []
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        for item in order.files:
            source = Path(item.path)
            destination = target_dir / source.name
            if source.resolve() == destination.resolve():
                continue  # уже на месте (повторная обработка того же заказа)
            if not source.exists():
                raise FileNotFoundError(f"исходник {source.name} не найден во входной папке")
            reused = False
            if destination.exists():
                if filecmp.cmp(source, destination, shallow=False):
                    # Тот же файл уже скопирован в Troubles прошлой проверкой: копия во
                    # входной папке лишняя.
                    reused = True
                else:
                    destination = _free_destination(destination)
            if reused:
                _retry_locked(source.unlink, source)
            else:
                _retry_locked(lambda: shutil.move(str(source), str(destination)), source)
            done.append((item, source, destination, reused))
            item.path = destination
    except Exception as exc:  # noqa: BLE001 — сбой переноса не роняет заказ
        info["move_error"] = str(exc).strip() or type(exc).__name__
        for item, source, destination, reused in reversed(done):
            try:
                if reused:
                    shutil.copy2(destination, source)
                else:
                    shutil.move(str(destination), str(source))
                item.path = source
            except OSError:
                logger.exception(
                    "order.broken_move_rollback_failed order_id=%s file=%s", order.order_id, source.name
                )
        logger.error(
            "order.broken_move_failed order_id=%s error=%s", order.order_id, info["move_error"]
        )
        order.broken_files = info
        return info
    info["moved"] = True
    for item in order.files:
        if getattr(item, "broken", None):
            reasons = [str(item.broken.get("reason") or BROKEN_FILE_MESSAGE)]
        else:
            reasons = [
                f"в заказе битый файл ({', '.join(broken_names)}): заказ возвращается целиком",
                *item.errors,
            ]
        try:
            (target_dir / f"{Path(item.path).name}.error.txt").write_text(
                _reason_text(Path(item.path).name, reasons), encoding="utf-8"
            )
        except OSError:
            logger.warning(
                "order.broken_reason_write_failed order_id=%s file=%s",
                order.order_id, Path(item.path).name, exc_info=True,
            )
    logger.info(
        "order.broken_moved order_id=%s broken=%s to=%s",
        order.order_id, ", ".join(broken_names), info["moved_to"],
    )
    order.broken_files = info
    return info
