"""Уборщик рабочих папок: удаляет артефакты заказов старше срока хранения.

Чистит только служебные папки входной папки (``MANAGED_DIRS``): копии исходников
(``Processed``, ``Troubles``, ``Cancelled``), корзина проводника
(``Deleted``), PDF всех статусов, превью, отчёты и кэш
превью. Сама входная папка (необработанные исходники), строгие папки (``CorelDRAW``)
и любые другие папки не трогаются никогда.

Возраст файла — ``max(mtime, ctime)``: перенос (``rename``) в ``Processed``/``Troubles``
сохраняет mtime клиента, а ctime обновляется, так что недавно перенесённый файл с
давним mtime не удаляется. Символические ссылки не разыменовываются и не удаляются.
Пустые подпапки удаляются, если сами старше ``EMPTY_DIR_GRACE_SECONDS`` (папку
``Troubles/<заказ>`` может прямо сейчас заполнять возврат), и только начиная с глубины
из ``MANAGED_DIRS``: корни и структурные подпапки (``PDF/Print`` — горячая папка печати,
``PDF/Checked``, ``Previews/Final``…) остаются всегда, даже пустые.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import errno
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import shutil
import stat
import threading
import time
from typing import Callable, Iterable


logger = logging.getLogger("image_magic.storage_cleanup")
# Пофайловый журнал удалений — отдельный логгер, чтобы не засорять image-magic.log.
file_logger = logging.getLogger("image_magic.storage_cleanup.files")
file_logger.propagate = False

DEFAULT_RETENTION_DAYS = 14
DEFAULT_INTERVAL_SECONDS = 6 * 60 * 60
INITIAL_DELAY_SECONDS = 10 * 60
EMPTY_DIR_GRACE_SECONDS = 60 * 60
LOG_MAX_BYTES = 10 * 1024 * 1024
LOG_BACKUP_COUNT = 5

# Папка относительно корня входной папки → наименьшая глубина пустой подпапки, которую
# можно удалить (1 — ``Troubles/<заказ>``; 2 — ``Previews/Final/<заказ>``, но не
# ``Previews/Final``). Порядок — порядок обхода.
MANAGED_DIRS: dict[str, int] = {
    "Processed": 1,
    "Troubles": 1,
    "Cancelled": 1,
    "Deleted": 1,
    "PDF": 2,
    "Previews": 2,
    "output_report": 2,
    ".preview-cache": 2,
}


@dataclass
class CleanupStats:
    root: str
    retention_days: float
    dry_run: bool
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    files_deleted: int = 0
    bytes_freed: int = 0
    dirs_deleted: int = 0
    files_kept: int = 0
    errors: int = 0
    per_dir: dict[str, dict[str, int]] = field(default_factory=dict)
    free_bytes_after: int | None = None
    cancelled: bool = False

    def as_dict(self) -> dict:
        return {
            "root": self.root,
            "retention_days": self.retention_days,
            "dry_run": self.dry_run,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "files_deleted": self.files_deleted,
            "bytes_freed": self.bytes_freed,
            "dirs_deleted": self.dirs_deleted,
            "files_kept": self.files_kept,
            "errors": self.errors,
            "per_dir": self.per_dir,
            "free_bytes_after": self.free_bytes_after,
            "cancelled": self.cancelled,
        }


def _age_reference(info: os.stat_result) -> float:
    return max(info.st_mtime, info.st_ctime)


def _within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def cleanup_root(
    root: Path,
    *,
    retention_days: float = DEFAULT_RETENTION_DAYS,
    dry_run: bool = False,
    now: float | None = None,
    managed_dirs: dict[str, int] | None = None,
    cancel: threading.Event | None = None,
    empty_dir_grace_seconds: float = EMPTY_DIR_GRACE_SECONDS,
) -> CleanupStats:
    """Удалить файлы старше ``retention_days`` в служебных папках ``root``."""

    if retention_days <= 0:
        raise ValueError("retention_days must be positive")
    root = Path(root).resolve()
    now = time.time() if now is None else now
    cutoff = now - retention_days * 86400
    stats = CleanupStats(root=str(root), retention_days=retention_days, dry_run=dry_run)

    for name, min_dir_depth in (MANAGED_DIRS if managed_dirs is None else managed_dirs).items():
        if cancel is not None and cancel.is_set():
            stats.cancelled = True
            break
        base = root / name
        try:
            base_info = os.lstat(base)
        except FileNotFoundError:
            continue
        except OSError as exc:
            stats.errors += 1
            logger.warning("storage_cleanup.dir_unreadable dir=%s error=%s", base, exc)
            continue
        if not stat.S_ISDIR(base_info.st_mode):
            continue  # симлинк или файл с именем служебной папки — не наше
        if not _within(base.resolve(), root):
            continue
        counters = {"files_deleted": 0, "bytes_freed": 0, "dirs_deleted": 0}
        stats.per_dir[name] = counters
        _clean_tree(
            base,
            depth=0,
            min_dir_depth=min_dir_depth,
            cutoff=cutoff,
            dir_cutoff=now - empty_dir_grace_seconds,
            dry_run=dry_run,
            stats=stats,
            counters=counters,
            cancel=cancel,
        )

    try:
        stats.free_bytes_after = shutil.disk_usage(root).free
    except OSError:
        stats.free_bytes_after = None
    stats.finished_at = time.time()
    return stats


def _clean_tree(
    directory: Path,
    *,
    depth: int,
    min_dir_depth: int,
    cutoff: float,
    dir_cutoff: float,
    dry_run: bool,
    stats: CleanupStats,
    counters: dict[str, int],
    cancel: threading.Event | None,
) -> bool:
    """Обойти папку; вернуть True, если в ней ничего не осталось."""

    try:
        entries = list(os.scandir(directory))
    except FileNotFoundError:
        return True
    except OSError as exc:
        stats.errors += 1
        logger.warning("storage_cleanup.dir_unreadable dir=%s error=%s", directory, exc)
        return False

    remaining = 0
    for entry in entries:
        if cancel is not None and cancel.is_set():
            stats.cancelled = True
            return False
        path = Path(entry.path)
        try:
            info = entry.stat(follow_symlinks=False)
        except FileNotFoundError:
            continue
        except OSError as exc:
            stats.errors += 1
            remaining += 1
            logger.warning("storage_cleanup.stat_failed path=%s error=%s", path, exc)
            continue

        if stat.S_ISLNK(info.st_mode):
            remaining += 1
            continue
        if stat.S_ISDIR(info.st_mode):
            empty = _clean_tree(
                path,
                depth=depth + 1,
                min_dir_depth=min_dir_depth,
                cutoff=cutoff,
                dir_cutoff=dir_cutoff,
                dry_run=dry_run,
                stats=stats,
                counters=counters,
                cancel=cancel,
            )
            if not empty or depth + 1 < min_dir_depth:
                remaining += 1
                continue
            # Время папки — после удаления файлов из неё оно свежее; берём mtime
            # из stat до обхода, чтобы только что созданную пустую папку не трогать.
            if _age_reference(info) > dir_cutoff:
                remaining += 1
                continue
            if dry_run:
                counters["dirs_deleted"] += 1
                stats.dirs_deleted += 1
                continue
            try:
                os.rmdir(path)
            except FileNotFoundError:
                continue
            except OSError as exc:
                remaining += 1
                if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                    stats.errors += 1
                    logger.warning("storage_cleanup.rmdir_failed dir=%s error=%s", path, exc)
                continue
            counters["dirs_deleted"] += 1
            stats.dirs_deleted += 1
            file_logger.info("DIR_DELETED %s", path)
            continue
        if not stat.S_ISREG(info.st_mode):
            remaining += 1
            continue
        if _age_reference(info) > cutoff:
            remaining += 1
            stats.files_kept += 1
            continue
        if not dry_run:
            try:
                os.unlink(path)
            except FileNotFoundError:
                continue  # забрали параллельно (Print, устаревший кэш CIFS)
            except OSError as exc:
                stats.errors += 1
                remaining += 1
                logger.warning("storage_cleanup.delete_failed path=%s error=%s", path, exc)
                continue
            file_logger.info(
                "DELETED %s size=%d mtime=%s",
                path,
                info.st_size,
                time.strftime("%Y-%m-%d %H:%M", time.localtime(_age_reference(info))),
            )
        counters["files_deleted"] += 1
        counters["bytes_freed"] += info.st_size
        stats.files_deleted += 1
        stats.bytes_freed += info.st_size
    return remaining == 0


def ensure_file_log(path: Path | None) -> logging.Handler | None:
    """Подключить пофайловый журнал удалений (один раз на путь)."""

    if path is None:
        return None
    target = str(Path(path).resolve())
    for handler in file_logger.handlers:
        if getattr(handler, "baseFilename", None) == target:
            return handler
    try:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            path, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUP_COUNT, encoding="utf-8"
        )
    except OSError as exc:
        logger.warning("storage_cleanup.log_unavailable path=%s error=%s", path, exc)
        return None
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    )
    file_logger.setLevel(logging.INFO)
    file_logger.addHandler(handler)
    return handler


def log_summary(stats: CleanupStats) -> None:
    gb = 1024 ** 3
    logger.info(
        "storage_cleanup.done root=%s dry_run=%s retention_days=%s files=%d freed_gb=%.2f "
        "dirs=%d kept=%d errors=%d free_gb=%s cancelled=%s per_dir=%s",
        stats.root,
        stats.dry_run,
        stats.retention_days,
        stats.files_deleted,
        stats.bytes_freed / gb,
        stats.dirs_deleted,
        stats.files_kept,
        stats.errors,
        f"{stats.free_bytes_after / gb:.1f}" if stats.free_bytes_after is not None else "?",
        stats.cancelled,
        {k: v["files_deleted"] for k, v in stats.per_dir.items()},
    )


async def run_storage_cleanup(
    roots: Callable[[], Iterable[Path]],
    stop: asyncio.Event,
    *,
    retention_days: float = DEFAULT_RETENTION_DAYS,
    initial_delay: float = INITIAL_DELAY_SECONDS,
    interval: float = DEFAULT_INTERVAL_SECONDS,
    on_result: Callable[[CleanupStats], None] | None = None,
) -> None:
    """Фоновая задача жизненного цикла приложения: чистка в потоке, затем сон."""

    cancel = threading.Event()
    delay = initial_delay
    while True:
        try:
            await asyncio.wait_for(stop.wait(), timeout=delay)
            cancel.set()
            return
        except TimeoutError:
            pass
        delay = interval
        for root in list(roots()):
            if stop.is_set():
                return
            # Остановка приложения прерывает обход между файлами.
            watcher = asyncio.create_task(_relay_stop(stop, cancel))
            try:
                stats = await asyncio.to_thread(
                    cleanup_root, root, retention_days=retention_days, cancel=cancel
                )
            except Exception:
                logger.exception("storage_cleanup.failed root=%s", root)
                continue
            finally:
                watcher.cancel()
            log_summary(stats)
            if on_result is not None:
                on_result(stats)


async def _relay_stop(stop: asyncio.Event, cancel: threading.Event) -> None:
    await stop.wait()
    cancel.set()
