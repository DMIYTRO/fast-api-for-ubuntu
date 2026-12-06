"""Upload corrected, ready PDFs to Sborka's review inbox."""

from __future__ import annotations

from ftplib import FTP, all_errors
import hashlib
import json
import logging
from pathlib import Path
from typing import Callable


logger = logging.getLogger("image_magic.ftp")
FTP_ERRORS = (OSError, *all_errors)


class ReviewUploadRetryable(RuntimeError):
    """The transfer outcome is uncertain and can be retried safely."""


class ReviewUploadConflict(RuntimeError):
    """The final remote name exists with bytes different from the queued PDF."""


class FtpReviewUploader:
    def __init__(self, host: str, username: str, password: str, *, timeout: int = 20,
                 ftp_factory: Callable[[], FTP] = FTP) -> None:
        self.host, self.username, self.password = host, username, password
        self.timeout, self.ftp_factory = timeout, ftp_factory

    def upload(self, path: Path, remote_name: str, *, retry: bool = False) -> None:
        path = Path(path)
        if not path.is_file():
            raise ReviewUploadRetryable(f"Не найден PDF для отправки: {path.name}")
        if not remote_name or remote_name in {".", ".."} or "/" in remote_name or "\\" in remote_name:
            raise ValueError("Имя PDF для FTP должно быть одним именем файла")
        expected = path.read_bytes()
        try:
            ftp = self._connect()
        except ReviewUploadRetryable:
            raise
        except FTP_ERRORS as exc:
            raise ReviewUploadRetryable(
                f"Не удалось подключиться к FTP для отправки {remote_name}"
            ) from exc
        try:
            existing = self._remote_bytes(ftp, remote_name)
            if existing is not None:
                if self._digest(existing) == self._digest(expected):
                    return
                if not retry:
                    raise ReviewUploadConflict(f"В Sborka уже есть другой файл {remote_name}")
                # A retry is allowed to replace an incomplete file only when its
                # bytes are a prefix of the queued source; unrelated bytes conflict.
                if not expected.startswith(existing):
                    raise ReviewUploadConflict(f"В Sborka уже есть другой файл {remote_name}")
            elif not retry:
                # Without RETR, existing names cannot safely be distinguished from
                # missing ones, so refuse to overwrite when SIZE reports presence.
                size = self._remote_size(ftp, remote_name)
                if size is not None:
                    raise ReviewUploadRetryable(
                        f"Не удалось проверить существующий файл {remote_name}; повторите отправку"
                    )
            try:
                with path.open("rb") as source:
                    ftp.storbinary(f"STOR {remote_name}", source)
            except FTP_ERRORS as exc:
                raise ReviewUploadRetryable(
                    f"Передача {remote_name} прервалась; повторите отправку"
                ) from exc
            if not self._verify_after_store(ftp, remote_name, expected):
                raise ReviewUploadRetryable(
                    f"FTP не подтвердил полный размер {remote_name}; повторите отправку"
                )
        except (ReviewUploadConflict, ReviewUploadRetryable):
            raise
        except FTP_ERRORS as exc:
            raise ReviewUploadRetryable(
                f"Не удалось отправить PDF {remote_name} в Sborka"
            ) from exc
        finally:
            self._close(ftp)

    def _connect(self) -> FTP:
        ftp = self.ftp_factory()
        try:
            ftp.connect(self.host, timeout=self.timeout)
            ftp.login(self.username, self.password)
            self._change_to_review(ftp)
            return ftp
        except Exception:
            self._close(ftp)
            raise

    @staticmethod
    def _close(ftp: FTP) -> None:
        try:
            ftp.quit()
        except FTP_ERRORS:
            try:
                ftp.close()
            except OSError:
                pass

    @staticmethod
    def _change_to_review(ftp: FTP) -> None:
        failures = []
        for directory in ("inbox/review", "review"):
            try:
                ftp.cwd(directory)
                return
            except all_errors as exc:
                failures.append(exc)
        raise ReviewUploadRetryable("FTP-папка inbox/review недоступна") from failures[-1]

    @staticmethod
    def _remote_bytes(ftp: FTP, name: str) -> bytes | None:
        chunks: list[bytes] = []
        try:
            ftp.retrbinary(f"RETR {name}", chunks.append)
        except all_errors as exc:
            # Only an explicit not-found response means absence; other protocol
            # errors make the result ambiguous and are handled via SIZE below.
            if isinstance(exc, all_errors[0]) and str(exc).startswith("550"):
                return None
            size = FtpReviewUploader._remote_size(ftp, name)
            if size is None:
                return None
            raise ReviewUploadRetryable(f"Не удалось проверить файл {name} в Sborka") from exc
        return b"".join(chunks)

    @staticmethod
    def _remote_size(ftp: FTP, name: str) -> int | None:
        try:
            size = ftp.size(name)
            return int(size) if size is not None else None
        except all_errors as exc:
            if isinstance(exc, all_errors[0]) and str(exc).startswith("550"):
                return None
            # SIZE is optional on FTP servers; None means unavailable.
            return None

    @staticmethod
    def _verify_after_store(ftp: FTP, name: str, expected: bytes) -> bool:
        try:
            actual_size = ftp.size(name)
        except all_errors:
            actual_size = None
        if actual_size is not None and int(actual_size) != len(expected):
            return False
        try:
            actual = FtpReviewUploader._remote_bytes(ftp, name)
        except ReviewUploadRetryable:
            actual = None
        if actual is not None:
            return FtpReviewUploader._digest(actual) == FtpReviewUploader._digest(expected)
        # STOR's successful completion reply is the strongest available signal
        # when this server consumes files and disallows RETR/SIZE.
        return actual_size is None

    @staticmethod
    def _digest(value: bytes) -> str:
        return hashlib.sha256(value).hexdigest()


def build_ftp_review_uploader(credentials_path: Path, *, timeout: int = 20) -> FtpReviewUploader:
    try:
        credentials = json.loads(Path(credentials_path).read_text(encoding="utf-8"))
        return FtpReviewUploader(
            str(credentials["host"]), str(credentials["username"]),
            str(credentials["password"]), timeout=timeout,
        )
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ReviewUploadRetryable(
            f"Некорректный файл FTP-учётных данных: {Path(credentials_path).name}"
        ) from exc
