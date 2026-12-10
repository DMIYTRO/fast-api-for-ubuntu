"""Уборка осиротевших снимков PDF callas во временной папке.

`services/callas/analysis.py` (префикс `callas-an-`) и
`services/callas/color_conversion.py` (префикс `callas-cmyk-`) копируют PDF в
`tempfile.TemporaryDirectory`. Если процесс убит посреди проверки, папка не
удаляется (2026-12-10: сирота 2.9 ГБ заполнил квоту tmpfs, дальше `Errno 122`).
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import stat
import tempfile
import time
from pathlib import Path

logger = logging.getLogger("image_magic.callas")

# Префиксы временных папок: см. analysis.py и color_conversion.py.
SNAPSHOT_PREFIXES = ("callas-an-", "callas-cmyk-")

# Таймаут задачи callas — 600 с (IMAGE_MAGIC_CALLAS_JOB_TIMEOUT_SECONDS); копирование + задача + запас.
# Параллельный процесс того же пользователя (pytest, CLI process_orders.py) может держать
# свежий снимок, поэтому безопасность удаления даёт именно возраст, а не «создано до нашего старта».
ORPHAN_AFTER_SECONDS = 1800.0

_NAME_RE = re.compile("^(?:" + "|".join(re.escape(p) for p in SNAPSHOT_PREFIXES) + ")")


def _dir_size_and_mtime(path: Path, dir_mtime: float) -> tuple[int, float]:
    """Размер файлов папки и самое свежее время изменения (папка + файлы первого уровня)."""
    size = 0
    newest = dir_mtime
    with os.scandir(path) as it:
        for entry in it:
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            size += st.st_size
            newest = max(newest, st.st_mtime)
    return size, newest


def sweep_orphan_callas_snapshots(
    root: Path | str | None = None,
    *,
    max_age_seconds: float = ORPHAN_AFTER_SECONDS,
    now: float | None = None,
    uid: int | None = None,
) -> list[Path]:
    """Удаляет старые папки `callas-an-*` / `callas-cmyk-*` своего пользователя; не бросает исключений."""
    removed: list[Path] = []
    try:
        base = Path(root) if root is not None else Path(tempfile.gettempdir())
        owner = os.getuid() if uid is None else uid
        current = time.time() if now is None else now
        names = [n for n in os.listdir(base) if _NAME_RE.match(n)]
    except OSError:
        return removed
    for name in names:
        path = base / name
        try:
            st = os.lstat(path)
            if not stat.S_ISDIR(st.st_mode) or st.st_uid != owner:
                continue
            size, newest = _dir_size_and_mtime(path, st.st_mtime)
            age = current - newest
            if age < max_age_seconds:
                continue
            shutil.rmtree(path)
            removed.append(path)
            logger.info(
                "callas.orphan_snapshot_removed path=%s size_bytes=%d age_s=%d",
                path, size, int(age),
            )
        except Exception as error:  # noqa: BLE001 - уборка не должна ронять приложение
            logger.warning(
                "callas.orphan_snapshot_remove_failed path=%s error=%s", path, error
            )
    return removed


async def run_orphan_snapshot_sweep(
    stop: asyncio.Event,
    *,
    interval: float = 1800.0,
    root: Path | str | None = None,
) -> None:
    """Убирает сироты сразу, затем каждые `interval` секунд, пока не выставлен `stop`."""
    while True:
        try:
            await asyncio.to_thread(sweep_orphan_callas_snapshots, root)
        except Exception:  # noqa: BLE001
            logger.exception("callas.orphan_snapshot_sweep_failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
            return
        except asyncio.TimeoutError:
            continue
