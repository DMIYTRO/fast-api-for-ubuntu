"""Recoverable publication. Only remove originals backed by verified archive copies."""
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import shutil
import time
import uuid

from sqlalchemy import select
from server.models import VizListRecord
from services.order_fetch import commit_noreplace

logger = logging.getLogger("image_magic.vizlist")


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def copy_verified(source: Path, target: Path, expected: str) -> None:
    with source.open("rb") as src, target.open("xb") as dst:
        shutil.copyfileobj(src, dst, 1024 * 1024)
        dst.flush()
        os.fsync(dst.fileno())
    if digest(target) != expected:
        raise ValueError("Контрольная сумма копии не совпала.")


class Journal:
    def __init__(self, sessions):
        self.sessions = sessions

    def save(self, key: str, status: str, data: dict) -> None:
        with self.sessions.begin() as db:
            db.merge(VizListRecord(id=key, status=status, updated=time.time(),
                                   payload=json.dumps(data, ensure_ascii=False)))

    def records(self, *statuses: str, limit=None, before=None) -> list[dict]:
        query = select(VizListRecord).where(VizListRecord.status.in_(statuses))
        if before is not None:
            query = query.where(VizListRecord.updated <= before)
        with self.sessions() as db:
            return [json.loads(row.payload) for row in db.scalars(
                query.order_by(VizListRecord.updated.desc()).limit(limit))]

    def finish(self, record: dict) -> None:
        if digest(Path(record["target"])) != record["hash"]:
            raise ValueError("Проверьте файл назначения перед завершением передачи.")
        for entry in record["files"]:
            original, backup = Path(entry["source"]), Path(entry["backup"])
            if digest(backup) != entry["hash"]:
                raise ValueError("Архивная копия изменилась.")
            try:
                stamp = original.lstat()
            except FileNotFoundError:
                continue
            if (not original.is_symlink() and stamp.st_mtime_ns == entry["mtime"]
                    and digest(original) == entry["hash"]
                    and original.lstat().st_mtime_ns == stamp.st_mtime_ns):
                original.unlink()
        record["sent_at"] = datetime.now(timezone.utc).isoformat()
        self.save(record["id"], "sent", record)

    def recover(self) -> list[str]:
        errors = []
        for record in self.records("publishing"):
            try:
                if not Path(record["target"]).exists():
                    self.save(record["id"], "interrupted", record)
                    continue
                self.finish(record)
            except (OSError, ValueError):
                errors.append(f'{record["filename"]}: проверьте незавершённую передачу и архив.')
        return errors

    def send(self, item: dict, archive: Path, operator: str, replace_hash: str | None) -> dict:
        target = Path(item["destination"]) / item["filename"]
        if not target.parent.is_dir() or target.is_symlink():
            raise ValueError("Проверьте папку назначения и имя файла.")
        existing = digest(target) if target.exists() else None
        if existing and existing != replace_hash:
            raise FileExistsError(target.name)
        key = uuid.uuid4().hex
        folder = archive / datetime.now().date().isoformat() / key
        folder.mkdir(parents=True)
        record = dict(id=key, operator=operator, filename=target.name, order_id=item["order_id"],
                      target=str(target), hash=item["output_hash"], files=[], replaced=bool(existing))
        for name, checksum in zip(item["paths"], item["hashes"], strict=True):
            source = Path(name)
            backup = folder / source.name
            stamp = source.lstat()
            if source.is_symlink():
                raise ValueError("Проверьте путь к исходнику.")
            copy_verified(source, backup, checksum)
            record["files"].append(dict(source=name, backup=str(backup), hash=checksum,
                                        mtime=stamp.st_mtime_ns))
        temp = target.with_name(f".{key}.part")
        try:
            copy_verified(Path(item["output"]), temp, record["hash"])
            if any(digest(Path(f["source"])) != f["hash"] for f in record["files"]):
                raise ValueError("Исходники изменились. Обновите список.")
            self.save(key, "publishing", record)
            if existing:
                if target.is_symlink() or digest(target) != existing:
                    self.save(key, "interrupted", record)
                    raise FileExistsError(target.name)
                os.replace(temp, target)
            else:
                try:
                    commit_noreplace(temp, target)
                except FileExistsError:
                    self.save(key, "interrupted", record)
                    raise
        finally:
            temp.unlink(missing_ok=True)
        self.finish(record)
        return record

    def cleanup(self) -> int:
        count = 0
        for record in self.records("sent", before=time.time() - 14 * 86400):
            try:
                self._check_archive(record)
                for entry in record["files"]:
                    path = Path(entry["backup"])
                    if path.exists():
                        path.unlink()
                        count += 1
                with self.sessions.begin() as db:
                    db.get(VizListRecord, record["id"]).status = "cleaned"
            except (OSError, ValueError):
                logger.warning("Архив Визлиста %s недоступен или изменён. Проверьте копии.", record["id"])
        return count

    @staticmethod
    def _check_archive(record: dict) -> None:
        for entry in record["files"]:
            path = Path(entry["backup"])
            if (path.parent.name != record["id"] or path.is_symlink()
                    or path.parent.resolve() != path.parent or not path.parent.is_dir()):
                raise ValueError("Проверьте расположение архива.")
            try:
                checksum = digest(path)
            except FileNotFoundError:
                continue
            if checksum != entry["hash"]:
                raise ValueError("Архивная копия изменена.")
