"""Битый файл клиента: распознавание при осмотре (заказ 26328948, 04.12.2026).

Битый — файл, который внешний инструмент запустил и не смог прочитать из-за его
содержимого: ``magick identify`` завершился с ошибкой (``CalledProcessError``; TIFF
26328948 обрезан при загрузке — после 16.7 МБ из 76.6 МБ одни нули, EXIF-каталог
указывает в нули), PDF не открывается (``PDF cannot be opened``). Не битые: превышение
времени и ненастроенный инструмент (``ExternalToolError``, ``TimeoutExpired``), пропавший
файл и отсутствующая программа (``FileNotFoundError``), нет прав, файл 0 байт, процесс
убит сигналом. Перед тем как назвать файл битым, осмотр повторяется один раз: сбой
сетевого диска на чтении не должен вернуть заказ клиенту.

Оператору — короткий текст ``BROKEN_FILE_MESSAGE`` без командной строки; техническая
подробность — в ``FileCheck.broken["detail"]`` и в журнале (``file.broken``).
"""

from __future__ import annotations

import os
import re
import struct
import subprocess
import zlib
from pathlib import Path
from typing import Any

#: Ошибка файла для оператора (``services/issue_groups.py``: код ``file_broken``).
BROKEN_FILE_MESSAGE = "битый файл: не открывается — пришлите файл заново"
#: Ошибка PDF, который pymupdf не открыл (``core/pdf_inspector.inspect_pdf``).
PDF_OPEN_FAILURE_PREFIX = "PDF cannot be opened"
#: Длина технической подробности в ``FileCheck.broken["detail"]``.
DETAIL_LIMIT = 500


def _chain(exc: BaseException) -> list[BaseException]:
    seen: list[BaseException] = []
    current: BaseException | None = exc
    while current is not None and current not in seen:
        seen.append(current)
        current = current.__cause__ or current.__context__
    return seen


def is_content_read_failure(exc: BaseException) -> bool:
    """Инструмент запустился и не прочитал файл (``CalledProcessError`` с кодом выхода > 0).

    Таймаут, ненастроенный или отсутствующий инструмент, пропавший файл, нет прав,
    убитый сигналом процесс — не битый файл.
    """
    # Импорт здесь: core.tool_runner тянет ImageMagick-обёртки, модуль остаётся лёгким.
    from core.tool_runner import ExternalToolError

    chain = _chain(exc)
    for item in chain:
        if isinstance(item, (subprocess.TimeoutExpired, ExternalToolError, FileNotFoundError, PermissionError)):
            return False
    for item in chain:
        if isinstance(item, subprocess.CalledProcessError):
            return isinstance(item.returncode, int) and item.returncode > 0
    return False


def pdf_open_failure(errors: list[str]) -> str | None:
    """Текст ошибки «PDF cannot be opened…» среди ошибок файла или ``None``."""
    return next((error for error in errors if str(error).startswith(PDF_OPEN_FAILURE_PREFIX)), None)


def file_is_present(path: Path) -> bool:
    """Файл на месте и не пустой: пропавший и 0-байтовый файл битым не называется."""
    try:
        return Path(path).is_file() and Path(path).stat().st_size > 0
    except OSError:
        return False


def failure_detail(exc: BaseException | str) -> str:
    """Техническая подробность (команда, stderr) для журнала, не для оператора."""
    if isinstance(exc, str):
        text = exc
    else:
        text = f"{type(exc).__name__}: {exc}"
        for item in _chain(exc):
            if isinstance(item, subprocess.CalledProcessError):
                stderr = item.stderr
                if isinstance(stderr, bytes):
                    stderr = stderr.decode("utf-8", "replace")
                if stderr and str(stderr).strip():
                    text = f"{text} stderr: {str(stderr).strip()}"
                break
    text = " ".join(text.split())
    return text if len(text) <= DETAIL_LIMIT else text[: DETAIL_LIMIT - 1] + "…"


def broken_info(detail: str) -> dict[str, Any]:
    """Значение ``FileCheck.broken``."""
    return {"reason": BROKEN_FILE_MESSAGE, "detail": detail}


# --------------------------------------------------------------------------- целостность

#: Ошибки ``core/pdf_inspector.inspect_pdf``, по которым PDF — битый: страниц нет вовсе,
#: или файл пришлось восстанавливать и после этого страница не читается (обрезанный или
#: забитый нулями PDF: MuPDF «чинит» таблицу ссылок, но содержимое страницы потеряно).
PDF_REPAIRED_PREFIX = "PDF required structural repair"
PDF_NO_PAGES_PREFIX = "PDF contains no pages"
_PDF_PAGE_UNINSPECTABLE_RE = re.compile(r"^Page \d+ cannot be inspected")

#: Окно в конце JPEG, где ищется маркер конца изображения (EOI) прежде полного просмотра.
_JPEG_TAIL_WINDOW = 1024 * 1024
_READ_BLOCK = 1024 * 1024


def pdf_content_failure(errors: list[str]) -> str | None:
    """Текст ошибки битого PDF (не открывается, нет страниц, страница не читается после
    восстановления) или ``None``."""
    texts = [str(error) for error in errors]
    opened = next((text for text in texts if text.startswith(PDF_OPEN_FAILURE_PREFIX)), None)
    if opened is not None:
        return opened
    no_pages = next((text for text in texts if text.startswith(PDF_NO_PAGES_PREFIX)), None)
    if no_pages is not None:
        return "; ".join(text for text in texts if text.startswith((PDF_REPAIRED_PREFIX, PDF_NO_PAGES_PREFIX)))
    if any(text.startswith(PDF_REPAIRED_PREFIX) for text in texts):
        pages = [text for text in texts if _PDF_PAGE_UNINSPECTABLE_RE.match(text)]
        if pages:
            return "; ".join([PDF_REPAIRED_PREFIX + " while opening", *pages])
    return None


def raster_integrity_problem(path: Path) -> str | None:
    """Почему растр обрезан или испорчен — или ``None``, если структура цела.

    ImageMagick обрезанный JPEG и PNG «читает» с предупреждением и кодом 0: недостающая
    часть картинки становится серой и ушла бы в печать. Поэтому структура файла
    проверяется отдельно, без декодирования изображения:

    * JPEG — сегменты до начала данных изображения (SOS) не выходят за конец файла, после
      них есть маркер конца изображения ``FFD9`` (в сжатых данных ``FF`` всегда идёт с
      ``00`` или маркером RST, так что ``FFD9`` там не встречается);
    * PNG — цепочка блоков идёт до ``IEND``, каждый блок целиком в файле, с верным типом и
      контрольной суммой CRC;
    * TIFF — все полосы/плитки изображения первого каталога лежат внутри файла.

    Нераспознанный формат или необычное устройство файла — ``None`` (не битый).
    """
    try:
        with open(path, "rb") as fh:
            head = fh.read(16)
            size = os.fstat(fh.fileno()).st_size
            if head[:3] == b"\xff\xd8\xff":
                return _jpeg_problem(fh, size)
            if head[:8] == b"\x89PNG\r\n\x1a\n":
                return _png_problem(fh, size)
            if head[:4] in (b"II*\x00", b"MM\x00*"):
                return _tiff_problem(fh, size, "<" if head[:2] == b"II" else ">")
    except OSError:
        return None
    return None


def _jpeg_problem(fh, size: int) -> str | None:
    pos = 2
    while True:
        fh.seek(pos)
        prefix = fh.read(2)
        if len(prefix) < 2:
            return f"JPEG обрезан: нет данных изображения (файл {size} байт)"
        if prefix[0] != 0xFF:
            return None  # необычное устройство — не судим
        marker = prefix[1]
        if marker == 0xFF:
            pos += 1  # заполняющий байт
            continue
        if marker == 0xD9:
            return "JPEG: конец изображения до начала данных"
        if marker == 0x01 or 0xD0 <= marker <= 0xD7:
            pos += 2
            continue
        raw = fh.read(2)
        if len(raw) < 2:
            return f"JPEG обрезан внутри сегмента 0xFF{marker:02X}"
        length = struct.unpack(">H", raw)[0]
        end = pos + 2 + length
        if length < 2 or end > size:
            return f"JPEG обрезан: сегмент 0xFF{marker:02X} выходит за конец файла"
        if marker == 0xDA:
            data_start = end
            break
        pos = end
    tail_start = max(data_start, size - _JPEG_TAIL_WINDOW)
    fh.seek(tail_start)
    if b"\xff\xd9" in fh.read():
        return None
    if tail_start > data_start:
        # Длинный «хвост» после конца изображения: просмотр всего файла.
        fh.seek(data_start)
        previous = b""
        while True:
            block = fh.read(_READ_BLOCK)
            if not block:
                break
            if b"\xff\xd9" in previous[-1:] + block:
                return None
            previous = block
    return "JPEG обрезан: нет маркера конца изображения (FFD9)"


def _png_problem(fh, size: int) -> str | None:
    pos = 8
    seen_idat = False
    while True:
        fh.seek(pos)
        header = fh.read(8)
        if len(header) < 8:
            return "PNG обрезан: нет блока IEND"
        length, kind = struct.unpack(">I", header[:4])[0], header[4:]
        if not kind.isalpha() or not kind.isascii():
            return f"PNG испорчен: неверный блок на смещении {pos}"
        if length > 0x7FFFFFFF or pos + 12 + length > size:
            return f"PNG обрезан: блок {kind.decode('ascii')} выходит за конец файла"
        crc = zlib.crc32(kind)
        remaining = length
        while remaining:
            block = fh.read(min(_READ_BLOCK, remaining))
            if not block:
                return f"PNG обрезан: блок {kind.decode('ascii')}"
            crc = zlib.crc32(block, crc)
            remaining -= len(block)
        stored = fh.read(4)
        if len(stored) < 4 or struct.unpack(">I", stored)[0] != (crc & 0xFFFFFFFF):
            return f"PNG испорчен: неверная контрольная сумма блока {kind.decode('ascii')}"
        if kind == b"IDAT":
            seen_idat = True
        if kind == b"IEND":
            return None if seen_idat else "PNG без данных изображения"
        pos += 12 + length


_TIFF_TYPE_SIZES = {3: ("H", 2), 4: ("I", 4)}


def _tiff_problem(fh, size: int, e: str) -> str | None:
    fh.seek(4)
    offset = struct.unpack(e + "I", fh.read(4))[0]
    if not 8 <= offset < size:
        return None  # необычный TIFF — судит ImageMagick
    fh.seek(offset)
    count = struct.unpack(e + "H", fh.read(2))[0]
    if not 0 < count <= 4096:
        return None
    table = fh.read(12 * count)
    if len(table) != 12 * count:
        return "TIFF обрезан: каталог изображения выходит за конец файла"
    fields: dict[int, tuple[int, int, bytes]] = {}
    for i in range(count):
        tag, kind, n = struct.unpack(e + "HHI", table[12 * i : 12 * i + 8])
        fields[tag] = (kind, n, table[12 * i + 8 : 12 * i + 12])

    def values(tag: int) -> list[int] | None:
        if tag not in fields:
            return None
        kind, n, raw = fields[tag]
        if kind not in _TIFF_TYPE_SIZES or not 0 < n <= 1_000_000:
            return None
        fmt, width = _TIFF_TYPE_SIZES[kind]
        if n * width <= 4:
            data = raw[: n * width]
        else:
            where = struct.unpack(e + "I", raw)[0]
            if where + n * width > size:
                return []
            fh.seek(where)
            data = fh.read(n * width)
        return list(struct.unpack(e + fmt * n, data))

    for offsets_tag, counts_tag, label in ((273, 279, "полосы"), (324, 325, "плитки")):
        offsets, counts = values(offsets_tag), values(counts_tag)
        if offsets is None or counts is None:
            continue
        if offsets == [] or counts == [] or len(offsets) != len(counts):
            return f"TIFF испорчен: таблица {label} изображения выходит за конец файла"
        for start, length in zip(offsets, counts):
            if start + length > size:
                return (
                    f"TIFF обрезан: данные изображения до {start + length} байт, "
                    f"а файл {size} байт"
                )
    return None
