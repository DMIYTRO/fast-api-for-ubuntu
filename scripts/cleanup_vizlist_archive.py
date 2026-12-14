"""Ежедневная очистка архива Визлиста по журналу завершённых передач."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server.database import Database
from server.settings import Settings
from services.vizlist.publisher import Journal


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Удалить архивные исходники Визлиста через 14 суток после успешной передачи."
    )
    parser.parse_args()
    database = Database(Settings.from_env().database_url)
    try:
        count = Journal(database.session_factory).cleanup()
    finally:
        database.dispose()
    print(f"Удалено архивных файлов Визлиста: {count}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
