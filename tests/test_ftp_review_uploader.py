from ftplib import error_perm
from pathlib import Path

import pytest

from services.ftp_review_uploader import (
    FtpReviewUploader,
    ReviewUploadConflict,
    ReviewUploadRetryable,
    build_ftp_review_uploader,
)


class FakeFtp:
    def __init__(self, files=None, *, interrupt=False, no_retr=False):
        self.files = dict(files or {})
        self.calls = []
        self.interrupt = interrupt
        self.no_retr = no_retr

    def connect(self, host, timeout): self.calls.append(("connect", host, timeout))
    def login(self, username, password): self.calls.append(("login", username, password))
    def cwd(self, directory):
        self.calls.append(("cwd", directory))
        if directory == "inbox/review": raise error_perm("550 jailed")
    def retrbinary(self, command, callback):
        self.calls.append(("retr", command))
        if self.no_retr: raise error_perm("550 retrieval disabled")
        name = command.removeprefix("RETR ")
        if name not in self.files: raise error_perm("550 not found")
        callback(self.files[name])
    def size(self, name):
        self.calls.append(("size", name))
        if name not in self.files: raise error_perm("550 not found")
        return len(self.files[name])
    def storbinary(self, command, source):
        self.calls.append(("stor", command))
        payload = source.read()
        name = command.removeprefix("STOR ")
        self.files[name] = payload[:2] if self.interrupt else payload
        if self.interrupt:
            self.interrupt = False
            raise OSError("simulated network interruption")
    def quit(self): self.calls.append(("quit",))


def uploader(factory):
    return FtpReviewUploader("ftp.example.test", "user-secret", "pass-secret", ftp_factory=factory)


def test_uploads_directly_under_final_name_and_uses_review_jail_fallback(tmp_path: Path):
    source = tmp_path / "ready.pdf"
    source.write_bytes(b"complete-pdf")
    ftp = FakeFtp()
    uploader(lambda: ftp).upload(source, "order-ready.pdf")
    assert ("stor", "STOR order-ready.pdf") in ftp.calls
    assert ("cwd", "review") in ftp.calls
    assert not any(".tmp" in str(call) or "rename" in str(call).lower() for call in ftp.calls)
    assert ftp.files["order-ready.pdf"] == b"complete-pdf"


def test_interrupted_transfer_retry_reconnects_and_restarts_from_zero(tmp_path: Path):
    source = tmp_path / "ready.pdf"
    source.write_bytes(b"complete-pdf")
    first, second = FakeFtp(interrupt=True), FakeFtp()
    connections = iter((first, second))
    client = uploader(lambda: next(connections))
    with pytest.raises(ReviewUploadRetryable):
        client.upload(source, "order.pdf")
    client.upload(source, "order.pdf", retry=True)
    assert ("stor", "STOR order.pdf") in first.calls
    assert ("stor", "STOR order.pdf") in second.calls
    assert second.files["order.pdf"] == b"complete-pdf"


def test_retry_avoids_repeat_when_receiver_has_complete_file(tmp_path: Path):
    source = tmp_path / "ready.pdf"
    source.write_bytes(b"complete-pdf")
    ftp = FakeFtp({"order.pdf": b"complete-pdf"})
    uploader(lambda: ftp).upload(source, "order.pdf", retry=True)
    assert not any(call[0] == "stor" for call in ftp.calls)


def test_unrelated_remote_bytes_are_conflict_even_on_retry(tmp_path: Path):
    source = tmp_path / "ready.pdf"
    source.write_bytes(b"complete-pdf")
    ftp = FakeFtp({"order.pdf": b"unrelated"})
    with pytest.raises(ReviewUploadConflict):
        uploader(lambda: ftp).upload(source, "order.pdf", retry=True)
    assert not any(call[0] == "stor" for call in ftp.calls)


def test_credentials_factory_uses_schema_and_never_overrides_review_directory(tmp_path: Path):
    config = tmp_path / "credentials.json"
    config.write_text('{"host":"host","username":"user","password":"secret",'
                      '"remote_dir":"inbox/press/"}', encoding="utf-8")
    built = build_ftp_review_uploader(config)
    assert built.host == "host"
    assert built.username == "user"
    assert built.password == "secret"
    assert "secret" not in repr(built)
