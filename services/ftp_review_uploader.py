"""Upload corrected, ready PDFs to Sborka's review inbox."""

from __future__ import annotations

from ftplib import FTP, all_errors
import hashlib
import json
from pathlib import Path
from typing import Callable


FTP_ERRORS = (OSError, *all_errors)
CHUNK_SIZE = 1024 * 1024


class ReviewUploadRetryable(RuntimeError):
    """The transfer outcome is uncertain and can be retried safely."""


class ReviewUploadConflict(RuntimeError):
    """The final remote name exists with bytes different from the queued PDF."""


class FtpReviewUploader:
    def __init__(
        self, host: str, username: str, password: str, *, timeout: int = 20,
        ftp_factory: Callable[[], FTP] = FTP,
    ) -> None:
        self.host, self.username, self.password = host, username, password
        self.timeout, self.ftp_factory = timeout, ftp_factory

    def upload(self, path: Path, remote_name: str, *, retry: bool = False) -> None:
        path = Path(path)
        if not path.is_file():
            raise ReviewUploadRetryable(f"Не найден PDF для отправки: {path.name}")
        if (
            not remote_name
            or remote_name in {".", ".."}
            or "/" in remote_name
            or "\\" in remote_name
            or "\r" in remote_name
            or "\n" in remote_name
            or Path(remote_name).suffix.lower() != ".pdf"
        ):
            raise ValueError("Имя для FTP должно быть безопасным именем PDF")
        snapshot = self._snapshot(path)
        try:
            ftp = self._connect()
        except ReviewUploadRetryable:
            raise
        except FTP_ERRORS as exc:
            raise ReviewUploadRetryable(
                f"Не удалось подключиться к FTP для отправки {remote_name}"
            ) from exc
        try:
            existing = self._compare_remote(ftp, remote_name, snapshot)
            if existing.state == "same":
                return
            if existing.state == "different":
                if not retry or not existing.is_prefix:
                    raise ReviewUploadConflict(f"В Sborka уже есть другой файл {remote_name}")
            elif existing.state == "present_unverified":
                raise ReviewUploadRetryable(
                    f"Не удалось проверить существующий файл {remote_name}; повторная отправка небезопасна"
                )
            elif existing.state == "indeterminate":
                raise ReviewUploadRetryable(f"Не удалось проверить имя {remote_name} в Sborka")
            try:
                with path.open("rb") as source:
                    ftp.storbinary(f"STOR {remote_name}", source)
            except FTP_ERRORS as exc:
                raise ReviewUploadRetryable(
                    f"Передача {remote_name} прервалась; повторите отправку"
                ) from exc
            if not self._verify_after_store(ftp, remote_name, snapshot):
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
    def _compare_remote(ftp: FTP, name: str, snapshot: "_Snapshot") -> "_RemoteState":
        digest = hashlib.sha256()
        offset = 0
        is_prefix = True
        try:
            def consume(chunk: bytes) -> None:
                nonlocal offset, is_prefix
                digest.update(chunk)
                if is_prefix:
                    is_prefix = snapshot.matches(offset, chunk)
                offset += len(chunk)

            ftp.retrbinary(f"RETR {name}", consume, blocksize=CHUNK_SIZE)
        except all_errors as exc:
            if offset == 0 and _explicit_not_found(exc):
                return _RemoteState("absent")
            size_state, size = FtpReviewUploader._remote_size(ftp, name)
            if size_state == "present":
                if size == snapshot.size:
                    return _RemoteState("present_unverified")
                return _RemoteState("different", is_prefix=False)
            if offset == 0 and size_state == "absent":
                return _RemoteState("absent")
            if size_state == "unsupported":
                # RETR failed for a reason other than an explicit missing name,
                # and SIZE cannot resolve it. Treat the remote state as unknown.
                return _RemoteState("indeterminate")
            return _RemoteState("indeterminate")
        if offset == snapshot.size and digest.hexdigest() == snapshot.digest:
            return _RemoteState("same")
        return _RemoteState("different", is_prefix=is_prefix and offset < snapshot.size)

    @staticmethod
    def _remote_size(ftp: FTP, name: str) -> tuple[str, int | None]:
        try:
            size = ftp.size(name)
            return ("present", int(size)) if size is not None else ("unsupported", None)
        except all_errors as exc:
            if _explicit_not_found(exc):
                return "absent", None
            if _unsupported(exc):
                return "unsupported", None
            return "indeterminate", None

    @staticmethod
    def _verify_after_store(ftp: FTP, name: str, snapshot: "_Snapshot") -> bool:
        try:
            actual_size = ftp.size(name)
        except all_errors:
            actual_size = None
        if actual_size is not None and int(actual_size) != snapshot.size:
            return False
        try:
            state = FtpReviewUploader._compare_remote(ftp, name, snapshot)
        except ReviewUploadRetryable:
            state = _RemoteState("indeterminate")
        if state.state == "same":
            return True
        # Once STOR received a successful final FTP response, exact SIZE plus a
        # server denying RETR is sufficient according to the receiver contract.
        return actual_size is not None and int(actual_size) == snapshot.size and state.state == "present_unverified"

    @staticmethod
    def _snapshot(path: Path) -> "_Snapshot":
        digest = hashlib.sha256()
        size = 0
        with path.open("rb") as source:
            while chunk := source.read(CHUNK_SIZE):
                digest.update(chunk)
                size += len(chunk)
        return _Snapshot(path, size, digest.hexdigest())


class _Snapshot:
    def __init__(self, path: Path, size: int, digest: str) -> None:
        self.path, self.size, self.digest = path, size, digest

    def matches(self, offset: int, chunk: bytes) -> bool:
        with self.path.open("rb") as source:
            source.seek(offset)
            return source.read(len(chunk)) == chunk


class _RemoteState:
    def __init__(self, state: str, *, is_prefix: bool = False) -> None:
        self.state, self.is_prefix = state, is_prefix


def _explicit_not_found(exc: BaseException) -> bool:
    message = str(exc).strip()
    return isinstance(exc, all_errors[0]) and message.startswith("550") and any(
        marker in message.lower() for marker in ("not found", "no such", "does not exist", "cannot find")
    )


def _unsupported(exc: BaseException) -> bool:
    message = str(exc).strip().lower()
    return message.startswith(("500", "501", "502", "504"))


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
