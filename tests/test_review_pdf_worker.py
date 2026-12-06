import hashlib
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from datetime import datetime, timezone

from server.models import Base, OrderAction, ReviewPdfUpload
from services.ftp_review_uploader import ReviewUploadConflict, ReviewUploadRetryable
from services.review_pdf_worker import ReviewPdfWorker


class FakeUploader:
    def __init__(self, error=None):
        self.error = error
        self.calls = []

    def upload(self, path, remote_name, *, retry=False):
        self.calls.append((Path(path).read_bytes(), remote_name, retry))
        if self.error:
            raise self.error


def setup(tmp_path: Path, *, expected=True, snapshot=None):
    engine = create_engine(f"sqlite:///{tmp_path / 'queue.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    source = tmp_path / "source.pdf"
    source.write_bytes(b"%PDF-review-payload")
    digest = hashlib.sha256(source.read_bytes()).hexdigest() if expected else None
    with factory() as session:
        action = OrderAction(
            id=1, order_result_id=1, action="correct_pdf", status="prepared",
            created_at=datetime.now(timezone.utc),
        )
        session.add(action)
        session.add(ReviewPdfUpload(
            id="job-1", order_action_id=1, source_path=str(source), sha256=digest,
            remote_name="order-fixed.pdf", status="pending", created_at=action.created_at,
            updated_at=action.created_at, next_attempt_at=action.created_at,
            snapshot_path=str(snapshot) if snapshot else None,
        ))
        session.commit()
    return engine, factory, source, digest


def worker(factory, tmp_path, uploader=None):
    class DatabaseStub:
        session_factory = factory
    return ReviewPdfWorker(DatabaseStub(), tmp_path / "spool", tmp_path / "credentials.json",
                           uploader=uploader, poll_seconds=0)


def test_capture_commits_verified_snapshot_and_reuses_it_after_crash(tmp_path):
    engine, factory, source, digest = setup(tmp_path)
    instance = worker(factory, tmp_path)
    assert instance.capture_one()
    snapshot = tmp_path / "spool/job-1.pdf"
    assert snapshot.read_bytes() == source.read_bytes()
    with factory() as session:
        job = session.get(ReviewPdfUpload, "job-1")
        assert job.snapshot_path == str(snapshot)
        assert job.sha256 == digest
    source.unlink()
    assert instance._snapshot(source, snapshot, digest) == digest
    engine.dispose()


def test_capture_rejects_source_hash_mismatch_and_releases_claim(tmp_path):
    engine, factory, _, _ = setup(tmp_path)
    with factory() as session:
        job = session.get(ReviewPdfUpload, "job-1")
        job.sha256 = "0" * 64
        session.commit()
    instance = worker(factory, tmp_path)
    assert instance.capture_one()
    with factory() as session:
        job = session.get(ReviewPdfUpload, "job-1")
        assert job.snapshot_path is None
        assert job.status == "retry"
        assert job.lease_until is None
    engine.dispose()


def test_upload_marks_complete_then_removes_committed_snapshot(tmp_path):
    snapshot = tmp_path / "spool/job-1.pdf"
    snapshot.parent.mkdir()
    snapshot.write_bytes(b"%PDF-review-payload")
    engine, factory, _, digest = setup(tmp_path, snapshot=snapshot)
    with factory() as session:
        session.get(ReviewPdfUpload, "job-1").sha256 = digest
        session.commit()
    uploader = FakeUploader()
    assert worker(factory, tmp_path, uploader).upload_one()
    assert uploader.calls == [(b"%PDF-review-payload", "order-fixed.pdf", False)]
    assert not snapshot.exists()
    with factory() as session:
        assert session.get(ReviewPdfUpload, "job-1").status == "uploaded"
    engine.dispose()


def test_conflict_blocks_job_and_invalid_snapshot_retries_without_ftp(tmp_path):
    snapshot = tmp_path / "spool/job-1.pdf"
    snapshot.parent.mkdir()
    snapshot.write_bytes(b"bad bytes")
    engine, factory, _, digest = setup(tmp_path, snapshot=snapshot)
    with factory() as session:
        session.get(ReviewPdfUpload, "job-1").sha256 = digest
        session.commit()
    uploader = FakeUploader(ReviewUploadConflict("conflict"))
    # Invalid local data is rejected before attempting FTP.
    assert worker(factory, tmp_path, uploader).upload_one()
    assert uploader.calls == []
    with factory() as session:
        row = session.get(ReviewPdfUpload, "job-1")
        assert row.status == "retry"
        row.next_attempt_at = datetime.now(timezone.utc)
        row.snapshot_path = str(snapshot)
        snapshot.write_bytes(b"%PDF-review-payload")
        session.commit()
    assert worker(factory, tmp_path, uploader).upload_one()
    with factory() as session:
        assert session.get(ReviewPdfUpload, "job-1").status == "blocked"
    engine.dispose()



def test_retries_ftp_from_persisted_snapshot_after_print_pdf_moves(tmp_path):
    engine, factory, source, _ = setup(tmp_path)
    first = FakeUploader(ReviewUploadRetryable("transfer interrupted"))
    initial_worker = worker(factory, tmp_path, first)
    assert initial_worker.capture_one()
    source.unlink()

    assert initial_worker.upload_one()
    with factory.begin() as session:
        job = session.get(ReviewPdfUpload, "job-1")
        assert job.status == "retry"
        assert Path(job.snapshot_path).is_file()
        job.next_attempt_at = datetime.now(timezone.utc)

    second = FakeUploader()
    assert worker(factory, tmp_path, second).upload_one()
    assert second.calls == [(b"%PDF-review-payload", "order-fixed.pdf", True)]
    with factory() as session:
        assert session.get(ReviewPdfUpload, "job-1").status == "uploaded"
    engine.dispose()
