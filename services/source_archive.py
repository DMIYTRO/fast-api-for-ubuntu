"""ZIP-архив исходных файлов клиента для кнопки скачивания в карточке заказа.

Заказ с несколькими файлами (лицо + оборот) скачивается одним архивом. Заказ комплекта
Sborka — архивом всего комплекта (его заказы, которые есть в запуске) с именем главного
заказа: ``<главный>.zip``; внутри у каждого заказа своя папка ``<номер заказа>/`` с файлами
под именами клиента. Одиночный заказ — ``<номер заказа>.zip`` без папок.

Файлы не пережимаются (макеты уже сжаты) и отдаются потоком: архив комплекта может быть
в гигабайты, на диск он не пишется. Чистая логика без HTTP — транспорт в
``server/source_archive_routes.py``.
"""

from __future__ import annotations

import logging
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from typing import Any, Callable, Iterator, Mapping

logger = logging.getLogger("image_magic.source_archive")

CHUNK_BYTES = 1024 * 1024
#: Символы, недопустимые в имени архива и папок.
_UNSAFE_NAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')


@dataclass(frozen=True)
class ArchivePlan:
    """Имя архива и ``(путь на диске, имя внутри архива)`` каждого файла."""

    name: str
    entries: list[tuple[Path, str]] = field(default_factory=list)


def _safe_part(value: Any, fallback: str) -> str:
    cleaned = _UNSAFE_NAME.sub("_", str(value or "")).strip(" .")
    return cleaned or fallback


def _order_kit(order: Mapping[str, Any], kits: Mapping[str, Mapping[str, Any]]) -> Mapping[str, Any] | None:
    kit = order.get("kit")
    if not isinstance(kit, Mapping):
        kit = kits.get(str(order.get("order_id") or ""))
    if isinstance(kit, Mapping) and int(kit.get("size") or 0) > 1 and kit.get("main_id"):
        return kit
    return None


def _kit_orders(
    run_orders: list[Mapping[str, Any]], kit: Mapping[str, Any], current: Mapping[str, Any],
) -> list[Mapping[str, Any]]:
    """Заказы запуска, входящие в комплект, в порядке комплекта; текущий — всегда среди них."""
    member_ids = [str(value) for value in kit.get("member_ids") or []]
    position = {value: index for index, value in enumerate(member_ids)}
    customer = str(current.get("customer_id") or "")
    members = [
        order for order in run_orders
        if str(order.get("order_id") or "") in position
        and str(order.get("customer_id") or "") == customer
    ]
    if not any(order is current for order in members):
        members.append(current)
    members.sort(key=lambda order: position.get(str(order.get("order_id") or ""), len(position)))
    return members


def _unique(name: str, taken: set[str]) -> str:
    candidate, counter = name, 1
    stem, suffix = PurePath(name).stem, PurePath(name).suffix
    while candidate.lower() in taken:
        counter += 1
        candidate = f"{stem} ({counter}){suffix}"
    taken.add(candidate.lower())
    return candidate


def plan_source_archive(
    run_orders: list[Mapping[str, Any]],
    order: Mapping[str, Any],
    kits: Mapping[str, Mapping[str, Any]],
    *,
    resolve_file: Callable[[Mapping[str, Any]], Path | None],
    download_name: Callable[[Mapping[str, Any], Path], str],
) -> ArchivePlan:
    """Что класть в архив для ``order``. ``resolve_file`` — путь файла или ``None``, если его нет."""
    kit = _order_kit(order, kits)
    orders = _kit_orders(run_orders, kit, order) if kit else [order]
    nested = len(orders) > 1
    if kit:
        name = _safe_part(kit["main_id"], "kit")
    else:
        name = _safe_part(order.get("order_id") or order.get("id"), "order")
    entries: list[tuple[Path, str]] = []
    seen_files: set[Path] = set()
    for member in orders:
        folder = _safe_part(member.get("order_id") or member.get("id"), "order") if nested else ""
        taken: set[str] = set()
        for item in member.get("files") or member.get("file_results") or []:
            path = resolve_file(item)
            if path is None or path in seen_files:
                continue
            seen_files.add(path)
            file_name = _unique(_safe_part(download_name(item, path), path.name), taken)
            entries.append((path, f"{folder}/{file_name}" if folder else file_name))
    return ArchivePlan(name=f"{name}.zip", entries=entries)


class _ChunkSink:
    """Невозвратный приёмник для ``ZipFile``: копит байты, ``drain`` отдаёт накопленное."""

    def __init__(self) -> None:
        self._chunks: list[bytes] = []
        self._position = 0

    def write(self, data: bytes) -> int:
        self._chunks.append(bytes(data))
        self._position += len(data)
        return len(data)

    def tell(self) -> int:
        return self._position

    def flush(self) -> None:
        pass

    def drain(self) -> bytes:
        data = b"".join(self._chunks)
        self._chunks.clear()
        return data


def iter_zip(entries: list[tuple[Path, str]]) -> Iterator[bytes]:
    """Поток ZIP без сжатия. Файл, исчезнувший после планирования, пропускается."""
    sink = _ChunkSink()
    with zipfile.ZipFile(sink, "w", zipfile.ZIP_STORED, allowZip64=True) as archive:
        for path, arcname in entries:
            try:
                info = zipfile.ZipInfo.from_file(path, arcname)
                info.compress_type = zipfile.ZIP_STORED
                source = path.open("rb")
            except OSError as exc:
                logger.warning("source_archive.skip path=%s error=%s", path, exc)
                continue
            with source, archive.open(info, "w", force_zip64=True) as target:
                while True:
                    chunk = source.read(CHUNK_BYTES)
                    if not chunk:
                        break
                    target.write(chunk)
                    data = sink.drain()
                    if data:
                        yield data
    tail = sink.drain()
    if tail:
        yield tail
