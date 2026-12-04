"""Уборщик рабочих папок из командной строки (то же, что фоновая задача сервиса).

Удаляет из служебных папок входной папки (Processed, Troubles, Cancelled, PDF, Previews,
output_report, .preview-cache) файлы старше срока хранения. Конфигурация — из
IMAGE_MAGIC_* (``Settings.from_env()``). Скрипт не импортирует ``control_panel`` и не
обращается к базе данных.

    python scripts/cleanup_storage.py --dry-run
    python scripts/cleanup_storage.py --days 14 --input /mnt/shared/inputFolders
"""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
import sys

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server.settings import Settings
from services.storage_cleanup import cleanup_root, ensure_file_log, log_summary


def main(argv: list[str] | None = None) -> int:
    settings = Settings.from_env()
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--input", type=Path, action="append",
                        help="входная папка (можно несколько); по умолчанию IMAGE_MAGIC_INPUT_DIR")
    parser.add_argument("--days", type=float, default=settings.storage_retention_days,
                        help="срок хранения в днях (по умолчанию %(default)s)")
    parser.add_argument("--dry-run", action="store_true", help="только посчитать, ничего не удалять")
    parser.add_argument("--json", action="store_true", help="итог в JSON")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if not args.dry_run:
        ensure_file_log(Path(settings.log_dir) / "storage-cleanup.log")

    roots = args.input or [settings.input_dir, *settings.storage_cleanup_extra_roots]
    results = []
    for root in roots:
        if not Path(root).is_dir():
            print(f"Папка не найдена: {root}", file=sys.stderr)
            return 2
        stats = cleanup_root(Path(root), retention_days=args.days, dry_run=args.dry_run)
        log_summary(stats)
        results.append(stats.as_dict())
        if not args.json:
            gb = 1024 ** 3
            verb = "будет удалено" if args.dry_run else "удалено"
            print(f"{root}: {verb} файлов {stats.files_deleted}, {stats.bytes_freed / gb:.2f} ГБ, "
                  f"папок {stats.dirs_deleted}; ошибок {stats.errors}")
            for name, counters in stats.per_dir.items():
                print(f"  {name}: {counters['files_deleted']} файлов, "
                      f"{counters['bytes_freed'] / gb:.2f} ГБ")
    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
    return 1 if any(item["errors"] for item in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
