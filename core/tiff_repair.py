"""TIFF с «пустыми» каталогами после изображения: читаемая копия для ImageMagick.

Некоторые программы дописывают в цепочку каталогов TIFF (IFD) после изображения
служебный каталог без картинки — например, с одним частным тегом 52545 (0xcd41)
и его данными (заказ 26264994). Photoshop такой каталог пропускает и открывает
файл без замечаний, а libtiff в ImageMagick останавливается на нём с
``TIFF directory is missing required "ImageLength" field`` и код возврата 1 —
и чтение параметров, и превью, и PDF такого файла падают.

``readable_tiff`` находит первый каталог без ``ImageWidth``/``ImageLength`` и
делает локальную копию, в которой цепочка обрывается перед ним (меняются только
4 байта ссылки на следующий каталог). Исходник клиента не меняется никогда.
Копия лежит во временной папке под исходным именем файла (``%f`` в выводе
``identify`` остаётся прежним) и переиспользуется, пока у исходника те же
размер и время изменения.

Второй случай (заказ 26329518, 04.12): в каталоге изображения записаны частные теги
TIFF/IT 34016–34031 с числом значений 0. Photoshop и Pillow файл открывают, а libtiff
отвечает ``Null count for "Tag 34022"`` и ImageMagick завершается с кодом 1 — файл
выглядел битым. ``find_zero_count_entries`` находит такие записи (только частные теги
≥ 32768: стандартный тег без значений копией не исправить), и в копии они убираются из
таблицы каталога (число записей уменьшается, ссылка на следующий каталог сдвигается
вслед за таблицей); сами данные изображения не меняются. ``core.tool_runner.run_command`` подставляет копию во
все вызовы ImageMagick, поэтому отдельные места обработки об этом не знают.
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import struct
import tempfile
import threading
import time
from collections import OrderedDict
from pathlib import Path


logger = logging.getLogger("image_magic.tiff_repair")

TIFF_SUFFIXES = (".tif", ".tiff")
#: Каталоги без изображения: обязательные теги ImageWidth и ImageLength.
_IMAGE_TAGS = {256, 257}
_MAX_IFDS = 64
_MAX_ENTRIES = 4096
_CACHE_SIZE = 512
#: Копии старше суток удаляются при создании новой.
_COPY_MAX_AGE_SECONDS = 24 * 3600

_lock = threading.Lock()
_cache: "OrderedDict[tuple[str, int, int], str | None]" = OrderedDict()


def repair_dir() -> Path:
    override = os.environ.get("IMAGE_MAGIC_TIFF_REPAIR_DIR")
    return Path(override) if override else Path(tempfile.gettempdir()) / "image-magic-tiff-repair"


def find_stray_ifd(path: str | os.PathLike[str]) -> tuple[int, int, list[int]] | None:
    """``(смещение поля «следующий IFD», номер каталога, теги)`` первого каталога без изображения.

    ``None`` — файл не TIFF, цепочка в порядке или устроена необычно (тогда
    ничего не трогаем). Первый каталог без изображения не считается: такой файл
    не чинится обрезкой.
    """
    try:
        with open(path, "rb") as fh:
            size = os.fstat(fh.fileno()).st_size
            head = fh.read(16)
            if len(head) < 8 or head[:2] not in (b"II", b"MM"):
                return None
            e = "<" if head[:2] == b"II" else ">"
            magic = struct.unpack(e + "H", head[2:4])[0]
            if magic == 42:
                big = False
                offset = struct.unpack(e + "I", head[4:8])[0]
            elif magic == 43 and len(head) >= 16:
                big = True
                offset = struct.unpack(e + "Q", head[8:16])[0]
            else:
                return None
            count_fmt, count_size = ("Q", 8) if big else ("H", 2)
            entry_size = 20 if big else 12
            ptr_fmt, ptr_size = ("Q", 8) if big else ("I", 4)

            seen: set[int] = set()
            previous_next_field: int | None = None
            index = 0
            while offset and index < _MAX_IFDS:
                if offset in seen or offset + count_size > size:
                    return None
                seen.add(offset)
                fh.seek(offset)
                count = struct.unpack(e + count_fmt, fh.read(count_size))[0]
                if not 0 < count <= _MAX_ENTRIES:
                    return None
                table = fh.read(count * entry_size)
                if len(table) != count * entry_size:
                    return None
                tags = [
                    struct.unpack(e + "H", table[i * entry_size : i * entry_size + 2])[0]
                    for i in range(count)
                ]
                if not _IMAGE_TAGS <= set(tags):
                    if index == 0 or previous_next_field is None:
                        return None
                    return previous_next_field, index, sorted(tags)
                previous_next_field = offset + count_size + count * entry_size
                raw = fh.read(ptr_size)
                if len(raw) != ptr_size:
                    return None
                offset = struct.unpack(e + ptr_fmt, raw)[0]
                index += 1
    except (OSError, struct.error):
        return None
    return None


#: Частные теги (≥ 32768) с числом значений 0 убираются из каталога в копии.
_PRIVATE_TAG_MIN = 32768


def find_zero_count_entries(path: str | os.PathLike[str]) -> list[tuple[int, bytes, list[int]]]:
    """Каталоги с частными тегами без значений: ``[(смещение каталога, новый каталог, теги)]``.

    Новый каталог — та же таблица без таких записей, с новым числом записей и прежней
    ссылкой на следующий каталог, дополненная нулями до прежней длины (записывается на
    место старого). Пустой список — чинить нечего или файл устроен необычно.
    """
    result: list[tuple[int, bytes, list[int]]] = []
    try:
        with open(path, "rb") as fh:
            size = os.fstat(fh.fileno()).st_size
            head = fh.read(16)
            if len(head) < 8 or head[:2] not in (b"II", b"MM"):
                return []
            e = "<" if head[:2] == b"II" else ">"
            magic = struct.unpack(e + "H", head[2:4])[0]
            if magic == 42:
                big = False
                offset = struct.unpack(e + "I", head[4:8])[0]
            elif magic == 43 and len(head) >= 16:
                big = True
                offset = struct.unpack(e + "Q", head[8:16])[0]
            else:
                return []
            count_fmt, count_size = ("Q", 8) if big else ("H", 2)
            entry_size = 20 if big else 12
            value_count_fmt = "Q" if big else "I"
            ptr_size = 8 if big else 4
            seen: set[int] = set()
            index = 0
            while offset and index < _MAX_IFDS:
                if offset in seen or offset + count_size > size:
                    return []
                seen.add(offset)
                fh.seek(offset)
                count = struct.unpack(e + count_fmt, fh.read(count_size))[0]
                if not 0 < count <= _MAX_ENTRIES:
                    return []
                table = fh.read(count * entry_size)
                raw_next = fh.read(ptr_size)
                if len(table) != count * entry_size or len(raw_next) != ptr_size:
                    return []
                kept: list[bytes] = []
                removed: list[int] = []
                tags: set[int] = set()
                for i in range(count):
                    entry = table[i * entry_size : (i + 1) * entry_size]
                    tag = struct.unpack(e + "H", entry[:2])[0]
                    tags.add(tag)
                    values = struct.unpack(e + value_count_fmt, entry[4 : 4 + struct.calcsize(value_count_fmt)])[0]
                    if values == 0 and tag >= _PRIVATE_TAG_MIN:
                        removed.append(tag)
                    else:
                        kept.append(entry)
                if not _IMAGE_TAGS <= tags:
                    break  # дальше — каталог без изображения, его обрезает find_stray_ifd
                if removed:
                    block = struct.pack(e + count_fmt, len(kept)) + b"".join(kept) + raw_next
                    old_length = count_size + count * entry_size + ptr_size
                    result.append((offset, block + b"\0" * (old_length - len(block)), removed))
                offset = struct.unpack(e + ("Q" if big else "I"), raw_next)[0]
                index += 1
    except (OSError, struct.error):
        return []
    return result


def readable_tiff(path: str | os.PathLike[str]) -> str | None:
    """Путь читаемой копии TIFF или ``None``, если исходник читается как есть."""
    source = os.fspath(path)
    try:
        stat = os.stat(source)
    except OSError:
        return None
    key = (os.path.realpath(source), stat.st_size, stat.st_mtime_ns)
    with _lock:
        if key in _cache:
            _cache.move_to_end(key)
            cached = _cache[key]
            if cached is None or os.path.isfile(cached):
                return cached
    result = _make_copy(source, key)
    with _lock:
        _cache[key] = result
        _cache.move_to_end(key)
        while len(_cache) > _CACHE_SIZE:
            _cache.popitem(last=False)
    return result


def _make_copy(source: str, key: tuple[str, int, int]) -> str | None:
    stray = find_stray_ifd(source)
    compact = find_zero_count_entries(source)
    if stray is None and not compact:
        return None
    digest = hashlib.sha256(repr(key).encode("utf-8")).hexdigest()[:24]
    base = repair_dir()
    target_dir = base / digest
    target = target_dir / os.path.basename(source)
    if target.is_file():
        return str(target)
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        _sweep(base, keep=target_dir)
        fd, tmp_name = tempfile.mkstemp(prefix=".part-", dir=target_dir)
        try:
            with os.fdopen(fd, "r+b") as out, open(source, "rb") as src:
                shutil.copyfileobj(src, out, 1024 * 1024)
                out.flush()
                check = find_stray_ifd(tmp_name)
                if (check is None) != (stray is None) or (
                    check is not None and stray is not None and check[0] != stray[0]
                ) or find_zero_count_entries(tmp_name) != compact:
                    raise OSError("исходник изменился во время копирования")
                for ifd_offset, block, _tags in compact:
                    out.seek(ifd_offset)
                    out.write(block)
                if stray is not None:
                    # Таблицы каталогов до обрезаемого не сдвигаются: сжатие пишет
                    # каталог на прежнее место, ссылка на следующий — сразу за таблицей.
                    next_field = stray[0]
                    for ifd_offset, block, tags in compact:
                        old_end = ifd_offset + len(block)
                        if ifd_offset < next_field < old_end:
                            width = 8 if _is_bigtiff(tmp_name) else 4
                            entry = 20 if width == 8 else 12
                            count_size = 8 if width == 8 else 2
                            old_count = (len(block) - count_size - width) // entry
                            next_field = ifd_offset + count_size + (old_count - len(tags)) * entry
                    out.seek(next_field)
                    out.write(b"\0" * (8 if _is_bigtiff(tmp_name) else 4))
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp_name, target)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
    except OSError as exc:
        logger.warning("tiff.repair_copy_failed path=%s error=%s", source, exc)
        return None
    if stray is not None:
        logger.warning(
            "tiff.stray_ifd_stripped path=%s ifd=%s tags=%s copy=%s", source, stray[1], stray[2], target
        )
    if compact:
        logger.warning(
            "tiff.zero_count_tags_stripped path=%s tags=%s copy=%s",
            source, sorted({tag for _o, _b, tags in compact for tag in tags}), target,
        )
    return str(target)


def _is_bigtiff(path: str) -> bool:
    with open(path, "rb") as fh:
        head = fh.read(4)
    e = "<" if head[:2] == b"II" else ">"
    return struct.unpack(e + "H", head[2:4])[0] == 43


def _sweep(base: Path, *, keep: Path) -> None:
    cutoff = time.time() - _COPY_MAX_AGE_SECONDS
    try:
        entries = list(base.iterdir())
    except OSError:
        return
    for entry in entries:
        if entry == keep:
            continue
        try:
            if entry.stat().st_mtime < cutoff:
                shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            continue


def substitute_magick_inputs(command: list[str]) -> list[str]:
    """Заменить входные TIFF с пустыми каталогами на читаемые копии.

    Только для ImageMagick (``magick``, ``identify``, ``convert``). У ``magick``
    без ``identify`` последний аргумент — выходной файл, его не трогаем.
    """
    if not command:
        return command
    tool = os.path.basename(command[0]).lower().removesuffix(".exe")
    if tool not in {"magick", "identify", "convert"}:
        return command
    is_identify = tool == "identify" or (len(command) > 1 and command[1] == "identify")
    last_input = len(command) if is_identify else len(command) - 1
    result = list(command)
    for position in range(1, last_input):
        value = command[position]
        path, frame = _split_frame(value)
        if not path.lower().endswith(TIFF_SUFFIXES) or not os.path.isfile(path):
            continue
        copy = readable_tiff(path)
        if copy is not None:
            result[position] = copy + frame
    return result


def _split_frame(value: str) -> tuple[str, str]:
    if value.endswith("]"):
        start = value.rfind("[")
        if start > 0:
            return value[:start], value[start:]
    return value, ""
