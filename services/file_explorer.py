"""Проводник по входной папке: список файлов и удаление входящих в корзину.

Смотреть можно всю входную папку, удалять — только входящие файлы: корень и папки полной
проверки (``strict_source_dirs``). Файл не стирается, а переносится в ``Deleted/``; оттуда
его убирает обычная очистка хранилища (``services/storage_cleanup.py``).
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
import stat
from typing import Any, Iterable

from services.order_fetch import commit_noreplace

logger = logging.getLogger("image_magic.file_explorer")

TRASH_DIR = "Deleted"
MAX_ENTRIES = 2000
_MAX_NAME_ATTEMPTS = 100


class ExplorerError(Exception):
    """Путь недоступен: сообщение показывается оператору."""


def _parts(relative: str) -> list[str]:
    """Части пути внутри входной папки; скрытые имена и выход наружу запрещены."""
    value = (relative or "").strip("/")
    if not value:
        return []
    parts = value.split("/")
    if any(not part or part.startswith(".") or "\0" in part for part in parts):
        raise ExplorerError("Недопустимый путь.")
    return parts


def _resolve(root: Path, parts: list[str]) -> Path:
    """Путь внутри ``root`` без перехода по символическим ссылкам."""
    current = root
    for part in parts:
        current = current / part
        if current.is_symlink():
            raise ExplorerError("Ссылки не открываются.")
    return current


def _can_delete_in(parts: list[str], strict_dirs: Iterable[str]) -> bool:
    return not parts or (len(parts) == 1 and parts[0] in set(strict_dirs))


def list_folder(root: Path, relative: str, strict_dirs: Iterable[str] = ()) -> dict[str, Any]:
    parts = _parts(relative)
    folder = _resolve(root, parts)
    if not folder.is_dir():
        raise ExplorerError("Папка не найдена.")
    folders: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []
    with os.scandir(folder) as entries:
        for entry in entries:
            if entry.name.startswith(".") or entry.is_symlink():
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:  # файл забрали, пока читали папку
                continue
            item = {"name": entry.name, "modified": info.st_mtime}
            if stat.S_ISDIR(info.st_mode):
                folders.append(item)
            elif stat.S_ISREG(info.st_mode):
                files.append({**item, "size": info.st_size})
    folders.sort(key=lambda item: item["name"].casefold())
    files.sort(key=lambda item: item["name"].casefold())
    return {
        "root": str(root),
        "path": "/".join(parts),
        "can_delete": _can_delete_in(parts, strict_dirs),
        "folders": folders,
        "files": files[:MAX_ENTRIES],
        "total_files": len(files),
    }


def _move_to_trash(source: Path, trash: Path) -> str:
    for attempt in range(1, _MAX_NAME_ATTEMPTS + 1):
        name = source.name if attempt == 1 else f"{source.stem} ({attempt}){source.suffix}"
        try:
            commit_noreplace(source, trash / name)
            return name
        except FileExistsError:
            continue
    raise OSError(f"в корзине слишком много файлов с именем {source.name}")


def delete_files(
    root: Path, relative_paths: Iterable[str], strict_dirs: Iterable[str] = ()
) -> dict[str, Any]:
    """Переносит файлы в ``Deleted/``; сбой одного файла не останавливает остальные."""
    strict = tuple(strict_dirs)
    deleted: list[str] = []
    failed: list[dict[str, str]] = []
    for relative in relative_paths:
        try:
            parts = _parts(relative)
            if not parts or not _can_delete_in(parts[:-1], strict):
                raise ExplorerError("Удалять можно только входящие файлы.")
            source = _resolve(root, parts)
            if not source.is_file():
                raise ExplorerError("Файл не найден.")
            trash = root / TRASH_DIR
            trash.mkdir(exist_ok=True)
            stored = _move_to_trash(source, trash)
        except ExplorerError as exc:
            failed.append({"path": relative, "message": str(exc)})
        except OSError as exc:
            logger.warning("file_explorer.delete_failed path=%s error=%s", relative, exc)
            failed.append({"path": relative, "message": exc.strerror or str(exc)})
        else:
            logger.info("file_explorer.deleted path=%s stored=%s", source, stored)
            deleted.append(relative)
    return {"deleted": deleted, "failed": failed}
