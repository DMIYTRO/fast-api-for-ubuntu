"""Background capture and upload loops for the durable review-PDF queue."""
from __future__ import annotations

import fcntl
import hashlib
import logging
import os
from pathlib import Path
from threading import Thread
import time

from server.database import Database
from server.settings import PROJECT_DIR, Settings
from services.ftp_review_uploader import (
    ReviewUploadConflict,
    ReviewUploadRetryable,
    build_ftp_review_uploader,
)
from services.review_upload_queue import (
    block_review_upload,
    claim_review_upload,
    mark_review_upload_captured,
    mark_review_upload_uploaded,
    retry_review_upload,
)

logger = logging.getLogger("image_magic.review_pdf_worker")
DEFAULT_SPOOL = Path("/var/lib/image-magic/review-pdfs")
POLL_SECONDS = 2
LEASE_SECONDS = 300


class ReviewPdfWorker:
    def __init__(self, database: Database, spool: Path, credentials: Path,
                 *, uploader=None, poll_seconds: float = POLL_SECONDS) -> None:
        self.database = database
        self.spool = Path(spool)
        self.credentials = Path(credentials)
        self._uploader = uploader
        self.poll_seconds = poll_seconds
        self._stop = False

    def capture_one(self) -> bool:
        with self.database.session_factory() as session:
            job = claim_review_upload(session, capture=True, lease_seconds=LEASE_SECONDS)
            if job is None:
                session.rollback()
                return False
            session.commit()
            job_id, source, expected = job.id, Path(job.source_path), job.sha256
        snapshot = self.spool / f"{job_id}.pdf"
        try:
            digest = self._snapshot(source, snapshot, expected)
            with self.database.session_factory() as session:
                mark_review_upload_captured(session, job_id, snapshot, digest)
                session.commit()
            return True
        except (OSError, ValueError) as exc:
            self._retry(job_id, f"snapshot failed: {type(exc).__name__}", capture=True)
            logger.warning("review_pdf.snapshot_failed job=%s reason=%s", job_id, type(exc).__name__)
            return True

    def upload_one(self) -> bool:
        with self.database.session_factory() as session:
            job = claim_review_upload(session, capture=False, lease_seconds=LEASE_SECONDS)
            if job is None:
                session.rollback()
                return False
            session.commit()
            job_id, snapshot = job.id, Path(job.snapshot_path)
            expected, remote_name, attempts = job.sha256, job.remote_name, job.attempt_count
        try:
            if not self._valid_snapshot(snapshot, expected):
                raise OSError("snapshot missing or hash mismatch")
            uploader = self._get_uploader()
            uploader.upload(snapshot, remote_name, retry=attempts > 1)
        except ReviewUploadConflict as exc:
            with self.database.session_factory() as session:
                block_review_upload(session, job_id, str(exc)[:500])
                session.commit()
            logger.error("review_pdf.blocked job=%s reason=remote_conflict", job_id)
            return True
        except ReviewUploadRetryable as exc:
            # Transport errors describe the phase without embedding remote replies.
            self._retry(job_id, str(exc)[:500])
            logger.warning("review_pdf.upload_retry job=%s reason=%s", job_id, exc)
            return True
        except (OSError, ValueError) as exc:
            self._retry(job_id, f"upload failed: {type(exc).__name__}")
            logger.warning("review_pdf.upload_retry job=%s reason=%s", job_id, type(exc).__name__)
            return True
        with self.database.session_factory() as session:
            mark_review_upload_uploaded(session, job_id)
            session.commit()
        snapshot.unlink(missing_ok=True)
        logger.info("review_pdf.uploaded job=%s", job_id)
        return True

    def run_forever(self) -> None:
        self.spool.mkdir(parents=True, exist_ok=True)
        capture_thread = Thread(target=self._capture_loop, name="review-pdf-capture", daemon=True)
        capture_thread.start()
        try:
            while not self._stop:
                try:
                    did_work = self.upload_one()
                except Exception as exc:
                    logger.warning("review_pdf.upload_loop_error reason=%s", type(exc).__name__)
                    did_work = False
                if not did_work:
                    time.sleep(self.poll_seconds)
        finally:
            self._stop = True
            capture_thread.join(timeout=5)

    def _capture_loop(self) -> None:
        while not self._stop:
            try:
                did_work = self.capture_one()
            except Exception as exc:
                logger.warning("review_pdf.capture_loop_error reason=%s", type(exc).__name__)
                did_work = False
            if not did_work:
                time.sleep(self.poll_seconds)

    def _get_uploader(self):
        if self._uploader is None:
            self._uploader = build_ftp_review_uploader(self.credentials, timeout=20)
        return self._uploader

    def _retry(self, job_id: str, error: str, *, capture: bool = False) -> None:
        with self.database.session_factory() as session:
            retry_review_upload(session, job_id, error, base_delay_seconds=30 if not capture else 60)
            session.commit()

    def _snapshot(self, source: Path, destination: Path, expected: str | None) -> str:
        self.spool.mkdir(parents=True, exist_ok=True)
        if self._valid_snapshot(destination, expected):
            return expected or self._hash_file(destination)
        destination.unlink(missing_ok=True)
        temporary = self.spool / f".{destination.stem}.part"
        temporary.unlink(missing_ok=True)
        digest = hashlib.sha256()
        try:
            with source.open("rb") as input_file, temporary.open("xb") as output:
                before = os.fstat(input_file.fileno())
                if before.st_size == 0 or input_file.read(5) != b"%PDF-":
                    raise ValueError("source is not a PDF")
                input_file.seek(0)
                while chunk := input_file.read(1024 * 1024):
                    digest.update(chunk)
                    output.write(chunk)
                after = os.fstat(input_file.fileno())
                if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                    raise ValueError("source changed while capturing the PDF")
                output.flush()
                os.fsync(output.fileno())
            actual = digest.hexdigest()
            if expected and actual != expected:
                raise ValueError("source hash does not match queued hash")
            os.replace(temporary, destination)
            dir_fd = os.open(self.spool, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
            return actual
        finally:
            temporary.unlink(missing_ok=True)

    @staticmethod
    def _hash_file(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
        return digest.hexdigest()

    @classmethod
    def _valid_snapshot(cls, path: Path, expected: str | None) -> bool:
        try:
            return path.is_file() and bool(expected) and cls._hash_file(path) == expected
        except OSError:
            return False


def run_worker(spool: Path = DEFAULT_SPOOL) -> None:
    settings = Settings.from_env()
    database = Database(settings.database_url)
    lock_path = Path(spool) / "worker.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+") as lock_file:
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            logger.info("review_pdf.worker_already_running")
            return
        worker = ReviewPdfWorker(
            database,
            spool,
            PROJECT_DIR / "sborka_ftp_credentials.json",
        )
        try:
            worker.run_forever()
        finally:
            database.dispose()
