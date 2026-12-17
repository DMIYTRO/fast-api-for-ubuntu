"""Убирает из входной папки файлы заказов, которые в Sborka уже не ждут препресса.

Для каждого файла во входной папке (корень и папки полной проверки, например
``CorelDRAW``, без вложенных папок) по номеру заказа из имени одним пакетным
``orderinfo`` читается статус в Sborka. Файлы заказа со статусом не из ``--allowed``
(по умолчанию только ``1`` «ждёт проверки препресса») переносятся в ``Deleted/`` так же,
как кнопка «Удалить» в проводнике «Файлы»: без перезаписи, через 14 дней их стирает
обычная очистка хранилища (``services/storage_cleanup.py``).

* Все файлы одного заказа (face, back, несколько PDF) решаются вместе.
* Подзаказ комплекта своей записи в ``orderinfo`` не имеет: его статус берётся из
  ``sets_array`` главного заказа, номер которого угадывается по имени файла
  (``…(клиент-заказ)_N`` → заказ − (N − 1), ``candidate_main_ids``).
* Заказ, которого Sborka не знает, и файлы без номера заказа в имени не трогаются.
* Если Sborka не ответила (после одного повтора), не удаляется ничего.
* Пока идёт или стоит в очереди проверка, скрипт ничего не удаляет (``--force``
  отключает эту проверку): её заказы ещё читаются из входной папки.

Без ``--apply`` только показывает, что было бы удалено. Скрипт не импортирует
``control_panel``; база открывается только на чтение.

    .venv/bin/python scripts/purge_sent_orders.py
    .venv/bin/python scripts/purge_sent_orders.py --apply
    .venv/bin/python scripts/purge_sent_orders.py --input /mnt/shared/inputFolders --json
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
import json
import logging
import os
from pathlib import Path
import sqlite3
import sys
import time
from typing import Any

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from processing.batch_processor import RESERVED_FOLDER_NAMES
from processing.filename_parser import ORDER_RE, UNCLOSED_ORDER_RE
from services.file_explorer import delete_files
from services.order_kits import candidate_main_ids
from services.sborka_status_guard import (
    DEFAULT_ALLOWED_STATUSES,
    status_label,
    statuses_from_order_info,
)

logger = logging.getLogger("image_magic.purge_sent_orders")

#: Входная папка на проде, если ``IMAGE_MAGIC_INPUT_DIR`` не задана.
DEFAULT_INPUT_DIR = Path("/mnt/shared/inputFolders")
#: Номеров в одном запросе ``orderinfo`` (200 отвечают за ~0.4 с).
CHUNK_SIZE = 200
#: Статусы проверки, при которых её файлы во входной папке трогать нельзя.
BUSY_RUN_STATUSES = ("queued", "running", "cancelling")

Fetcher = Callable[[Sequence[str]], list[dict[str, Any]]]


class SborkaUnavailable(RuntimeError):
    """Sborka не ответила: без статуса удалять нельзя."""


@dataclass
class OrderFiles:
    order_id: str
    files: list[str] = field(default_factory=list)  # пути относительно входной папки
    status: str | None = None
    kit_main_id: str | None = None  # статус взят из sets_array этого главного заказа

    @property
    def label(self) -> str:
        if self.status is None:
            return "нет в Sborka"
        return status_label(self.status) or "неизвестный статус"


def order_id_of(name: str) -> str | None:
    stem = Path(name).stem
    match = ORDER_RE.search(stem) or UNCLOSED_ORDER_RE.search(stem)
    return match.group(2) if match else None


def scan_input(root: Path, strict_dirs: Iterable[str]) -> tuple[dict[str, OrderFiles], list[str]]:
    """Заказы входной папки и файлы без номера заказа (их скрипт не трогает)."""
    orders: dict[str, OrderFiles] = {}
    unnamed: list[str] = []
    folders = [""] + [
        name for name in strict_dirs if name and name.casefold() not in RESERVED_FOLDER_NAMES
    ]
    for folder in folders:
        directory = root / folder if folder else root
        try:
            entries = sorted(os.scandir(directory), key=lambda entry: entry.name)
        except FileNotFoundError:
            continue
        for entry in entries:
            if entry.name.startswith(".") or not entry.is_file(follow_symlinks=False):
                continue
            relative = f"{folder}/{entry.name}" if folder else entry.name
            order_id = order_id_of(entry.name)
            if order_id is None:
                unnamed.append(relative)
                continue
            orders.setdefault(order_id, OrderFiles(order_id)).files.append(relative)
    return orders, unnamed


def _fetch_with_retry(
    fetcher: Fetcher, ids: Sequence[str], *, retries: int, pause: float,
    sleep: Callable[[float], None],
) -> list[dict[str, Any]]:
    attempt = 0
    while True:
        try:
            return list(fetcher(ids))
        except Exception as exc:
            if attempt >= retries:
                raise SborkaUnavailable(str(exc) or type(exc).__name__) from exc
            attempt += 1
            sleep(pause)


def resolve_statuses(
    orders: Mapping[str, OrderFiles],
    fetcher: Fetcher,
    *,
    chunk_size: int = CHUNK_SIZE,
    retries: int = 1,
    pause: float = 1.0,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Заполняет ``status`` и ``kit_main_id`` заказов по ``orderinfo``."""
    requested: list[str] = []
    for order in orders.values():
        candidates = candidate_main_ids(
            {"order_id": order.order_id, "files": [{"name": Path(p).name} for p in order.files]}
        )
        for order_id in (order.order_id, *sorted(candidates)):
            if order_id.isdigit() and order_id not in requested:
                requested.append(order_id)
    records: list[dict[str, Any]] = []
    for start in range(0, len(requested), max(1, chunk_size)):
        records.extend(
            _fetch_with_retry(
                fetcher, requested[start:start + chunk_size],
                retries=retries, pause=pause, sleep=sleep,
            )
        )
    statuses = statuses_from_order_info(records)
    own_ids = {str(record.get("id") or "").strip() for record in records}
    kit_of: dict[str, str] = {}
    for record in records:
        main_id = str(record.get("id") or "").strip()
        for member in record.get("sets_array") or []:
            if isinstance(member, Mapping):
                member_id = str(member.get("id") or "").strip()
                if member_id and member_id != main_id:
                    kit_of.setdefault(member_id, main_id)
    for order in orders.values():
        order.status = statuses.get(order.order_id)
        if order.status is not None and order.order_id not in own_ids:
            order.kit_main_id = kit_of.get(order.order_id)


def to_remove(orders: Mapping[str, OrderFiles], allowed: Iterable[str]) -> list[OrderFiles]:
    allowed = set(allowed)
    return [
        order for order in orders.values()
        if order.status is not None and order.status not in allowed
    ]


def busy_runs(database_url: str) -> list[tuple[str, str]] | None:
    """Идущие и ждущие в очереди проверки; ``None``, если базу не открыть (не SQLite)."""
    prefix = "sqlite:///"
    if not database_url.startswith(prefix):
        return None
    path = Path(database_url[len(prefix):])
    if not path.is_file():
        return None
    marks = ",".join("?" for _ in BUSY_RUN_STATUSES)
    with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as connection:
        return [
            (str(run_id), str(status))
            for run_id, status in connection.execute(
                f"select id, status from check_runs where status in ({marks})",
                BUSY_RUN_STATUSES,
            )
        ]


def _report(removable: list[OrderFiles], kept: list[OrderFiles], unnamed: list[str]) -> None:
    for order in sorted(removable, key=lambda item: (item.status or "", item.order_id)):
        kit = f", комплект {order.kit_main_id}" if order.kit_main_id else ""
        print(f"{order.order_id}: статус {order.status} «{order.label}»{kit}")
        for name in order.files:
            print(f"    {name}")
    unknown = [order for order in kept if order.status is None]
    waiting = len(kept) - len(unknown)
    print()
    print(f"К удалению: заказов {len(removable)}, файлов {sum(len(o.files) for o in removable)}")
    print(f"Остаются: ждут препресса {waiting}, нет в Sborka {len(unknown)}"
          f"{' (' + ', '.join(o.order_id for o in unknown) + ')' if unknown else ''}, "
          f"файлов без номера заказа {len(unnamed)}")


def main(argv: list[str] | None = None, *, fetcher: Fetcher | None = None) -> int:
    from server.settings import Settings
    from services.sborka_integration import build_order_info_fetcher

    settings = Settings.from_env()
    default_input = (
        settings.input_dir if os.environ.get("IMAGE_MAGIC_INPUT_DIR") else DEFAULT_INPUT_DIR
    )
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--input", type=Path, default=default_input,
                        help="входная папка (по умолчанию %(default)s)")
    parser.add_argument("--allowed", default=",".join(sorted(DEFAULT_ALLOWED_STATUSES)),
                        help="статусы Sborka, при которых файлы остаются (через запятую)")
    parser.add_argument("--apply", action="store_true",
                        help="перенести файлы в Deleted/ (без флага — только показать)")
    parser.add_argument("--force", action="store_true",
                        help="удалять, даже если идёт проверка")
    parser.add_argument("--json", action="store_true", help="итог в JSON")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    root: Path = args.input
    if not root.is_dir():
        print(f"Папка не найдена: {root}", file=sys.stderr)
        return 2
    allowed = {item.strip() for item in args.allowed.split(",") if item.strip()}
    if not allowed:
        print("--allowed пуст: удалилось бы всё", file=sys.stderr)
        return 2
    if fetcher is None:
        fetcher = build_order_info_fetcher(
            settings.sborka_api_dir, timeout=settings.sborka_timeout_seconds
        )
        if fetcher is None:
            print(f"Нет ключа или клиента Sborka в {settings.sborka_api_dir}", file=sys.stderr)
            return 2

    orders, unnamed = scan_input(root, settings.strict_source_dirs)
    try:
        resolve_statuses(orders, fetcher)
    except SborkaUnavailable as exc:
        print(f"Sborka не ответила ({exc}); ничего не удалено.", file=sys.stderr)
        return 3
    removable = to_remove(orders, allowed)
    removable_ids = {order.order_id for order in removable}
    kept = [order for order in orders.values() if order.order_id not in removable_ids]

    result: dict[str, Any] = {
        "input": str(root),
        "allowed": sorted(allowed),
        "applied": False,
        "remove": [
            {"order_id": o.order_id, "status": o.status, "label": o.label,
             "kit_main_id": o.kit_main_id, "files": o.files}
            for o in removable
        ],
        "kept_waiting": sorted(o.order_id for o in kept if o.status is not None),
        "kept_unknown": sorted(o.order_id for o in kept if o.status is None),
        "unnamed_files": unnamed,
        "deleted": [],
        "failed": [],
    }
    if not args.json:
        _report(removable, kept, unnamed)

    exit_code = 0
    if args.apply and removable:
        runs = [] if args.force else busy_runs(settings.database_url)
        if runs:
            sys.stdout.flush()
            print(
                "Идёт проверка (" + ", ".join(f"{run_id[:8]} {status}" for run_id, status in runs)
                + "): файлы не удалены. Повторите после её окончания или с --force.",
                file=sys.stderr,
            )
            return 4
        log_path = Path(settings.log_dir) / "purge-sent-orders.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(log_path, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
        loggers = [logging.getLogger(name) for name in (logger.name, "image_magic.file_explorer")]
        for item in loggers:
            item.setLevel(logging.INFO)
            item.addHandler(handler)
        try:
            for order in removable:
                logger.info(
                    "purge_sent_orders.order order=%s status=%s kit_main=%s files=%d",
                    order.order_id, order.status, order.kit_main_id or "-", len(order.files),
                )
            outcome = delete_files(
                root, [name for order in removable for name in order.files],
                settings.strict_source_dirs,
            )
        finally:
            for item in loggers:
                item.removeHandler(handler)
            handler.close()
        result.update(applied=True, deleted=outcome["deleted"], failed=outcome["failed"])
        if not args.json:
            print(f"Перенесено в {root / 'Deleted'}: {len(outcome['deleted'])} файлов")
            for item in outcome["failed"]:
                print(f"  не удалось: {item['path']} — {item['message']}", file=sys.stderr)
        exit_code = 1 if outcome["failed"] else 0
    elif removable and not args.json:
        print("Это пробный прогон: чтобы перенести файлы в Deleted/, добавьте --apply.")
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
