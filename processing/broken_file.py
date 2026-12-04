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

import subprocess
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
