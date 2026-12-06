"""Перенос готовых PDF из Print в PDF_VIZ_LIST каждые пять минут."""

from __future__ import annotations

import argparse
from collections.abc import Callable
import fcntl
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server.database import Database
from server.settings import Settings
from services.order_fetch import commit_noreplace
from services.review_upload_queue import print_path_has_review_hold
from sqlalchemy.exc import SQLAlchemyError

SOURCE = Path("/mnt/shared/inputFolders/PDF/Print")
DESTINATION = Path("/mnt/work20/WORK/PDF_VIZ_LIST")
LOG_PATH = Path(__file__).resolve().parents[1] / "logs/move_print_pdfs.log"
INTERVAL_SECONDS = 300
logger = logging.getLogger("move_print_pdfs")

Signature = tuple[int, int, int, int, int]


def signature(info: os.stat_result) -> Signature:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def move_pdf(
    source: Path, destination: Path, observed: Signature,
    *, hold: Callable[[Path], bool] | None = None,
) -> None:
    target = destination / source.name
    if hold is not None and hold(source):
        return
    temporary = None
    try:
        with source.open("rb") as original:
            if signature(os.fstat(original.fileno())) != observed:
                return
            if not original.read(5).startswith(b"%PDF-"):
                return
            original.seek(max(0, observed[2] - 4096))
            if not original.read().rstrip(b"\x00\t\n\x0c\r ").endswith(b"%%EOF"):
                return
            original.seek(0)
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=destination, prefix=".print-pdf-", suffix=".part", delete=False
            ) as output:
                temporary = Path(output.name)
                shutil.copyfileobj(original, output, length=1024 * 1024)
                output.flush()
                os.fsync(output.fileno())
                if output.tell() != observed[2]:
                    raise OSError("Размер копии отличается от размера оригинала")
            if signature(os.fstat(original.fileno())) != observed:
                return
        if signature(source.lstat()) != observed or (hold is not None and hold(source)):
            return
        commit_noreplace(temporary, target)
        if target.stat().st_size != observed[2] or signature(source.lstat()) != observed:
            raise OSError("После публикации изменился исходник или размер копии")
        source.unlink()
        logger.info("Перенесён %s → %s (%d байт)", source, target, observed[2])
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def scan(
    source: Path, destination: Path, previous: dict[Path, Signature],
    *, hold: Callable[[Path], bool] | None = None,
) -> dict[Path, Signature]:
    current = {}
    for path in source.iterdir():
        if path.suffix.lower() != ".pdf":
            continue
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_size == 0:
                continue
            observed = signature(info)
            current[path] = observed
            if previous.get(path) == observed:
                move_pdf(path, destination, observed, hold=hold)
        except FileExistsError:
            logger.warning("Файл %s уже есть в %s, исходник сохранён", path.name, destination)
        except (OSError, SQLAlchemyError) as exc:
            logger.error("Ошибка переноса %s: %s", path, exc)
    return current


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=SOURCE, help="Папка Print")
    args = parser.parse_args()

    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(LOG_PATH, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    settings = Settings.from_env()
    database = Database(settings.database_url) if settings.review_upload_enabled else None

    def review_hold(path: Path) -> bool:
        with database.session_factory() as session:
            return print_path_has_review_hold(session, path.resolve())

    with LOG_PATH.with_suffix(".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("Переносчик уже запущен", file=sys.stderr)
            return 1

        logger.info("Запуск переноса %s → %s", args.source, DESTINATION)
        previous = {}
        while True:
            started = time.monotonic()
            try:
                DESTINATION.stat()
                mount = subprocess.check_output(
                    ["findmnt", "-n", "-o", "SOURCE", "-T", str(DESTINATION)], text=True
                )
                if "//10.20.2.20/a" not in mount.splitlines():
                    raise OSError(f"Шара //10.20.2.20/a недоступна через {DESTINATION}")
                previous = scan(
                    args.source, DESTINATION, previous, hold=review_hold if database else None,
                )
            except (OSError, subprocess.CalledProcessError) as exc:
                logger.error("Обход папки пропущен: %s", exc)
                previous = {}
            time.sleep(max(0, INTERVAL_SECONDS - (time.monotonic() - started)))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)
