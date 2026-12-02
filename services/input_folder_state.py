"""Сколько исходников лежит во входной папке (корень и папки полной проверки).

Нужно таймеру «Получить заказ» (``services/auto_fetch.py``): новая партия не берётся, пока во
входной папке остались файлы прошлой — их проверка снова забрала бы вместе с новыми.
Правила отбора те же, что у ``BatchProcessor.scan``: корень и каждая папка
``strict_source_dirs`` без вложенности, имена с точкой в начале (служебные, временные
``.imfetch-*.part``) не считаются. В отличие от ``scan`` папки ничего не создаёт.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable

from processing.batch_processor import (
    REJECTED_EXTENSIONS,
    RESERVED_FOLDER_NAMES,
    SUPPORTED_EXTENSIONS,
)

_WANTED = SUPPORTED_EXTENSIONS | REJECTED_EXTENSIONS


def _count_in(folder: Path) -> int:
    count = 0
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                if (
                    not entry.name.startswith(".")
                    and Path(entry.name).suffix.lower() in _WANTED
                    and entry.is_file()
                ):
                    count += 1
    except FileNotFoundError:
        return 0
    return count


def count_source_files(input_dir: Path | str, strict_dirs: Iterable[str] = ()) -> int:
    """Число исходных файлов в корне ``input_dir`` и в его папках полной проверки.

    Сбой чтения (``OSError``, кроме отсутствия папки) пробрасывается: таймер не должен
    принимать нечитаемую папку за пустую.
    """
    root = Path(input_dir)
    total = _count_in(root)
    for name in strict_dirs:
        if name.casefold() in RESERVED_FOLDER_NAMES:
            continue
        total += _count_in(root / name)
    return total
