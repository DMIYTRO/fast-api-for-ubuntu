from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from server.models import Base, CheckRun, OrderAction, OrderResult, ReviewPdfUpload
from services.review_upload_queue import (
    claim_review_upload, enqueue_review_upload, mark_review_upload_captured,
    mark_review_upload_uploaded, print_path_has_review_hold, retry_review_upload,
)


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'queue.sqlite'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    with factory.begin() as session:
        run = CheckRun(id="run", input_path=".", direction="face")
        session.add(run)
        session.flush()
        order = OrderResult(run_id=run.id, order_id="order")
        session.add(order)
        session.flush()
        action = OrderAction(order_result_id=order.id, action="review_pdf", status="prepared")
        session.add(action)
        session.flush()
        action_id = action.id
    yield factory, action_id
    engine.dispose()


def test_enqueue_idempotence_and_conflicting_reservation(db, tmp_path):
    factory, action_id = db
    path = tmp_path / "fixed.pdf"
    with factory.begin() as session:
        enqueue_review_upload(session, order_action_id=action_id, source_path=path,
                              remote_name="fixed.pdf", sha256=None, change_codes=[3], issue_codes=["A"])
        first_id = session.scalar(select(ReviewPdfUpload.id))
    with factory.begin() as session:
        enqueue_review_upload(session, order_action_id=action_id, source_path=path,
                              remote_name="fixed.pdf", sha256=None, change_codes=[3], issue_codes=["A"])
        assert session.query(ReviewPdfUpload).count() == 1
    with factory.begin() as session:
        with pytest.raises(ValueError):
            enqueue_review_upload(session, order_action_id=action_id, source_path=path,
                                  remote_name="other.pdf", sha256=None, change_codes=[], issue_codes=[])
        assert session.get(ReviewPdfUpload, first_id) is not None


def test_capture_claim_then_upload_claim_and_retry_durability(db, tmp_path):
    factory, action_id = db
    path = tmp_path / "fixed.pdf"
    with factory.begin() as session:
        enqueue_review_upload(session, order_action_id=action_id, source_path=path,
                              remote_name="fixed.pdf", sha256=None, change_codes=[], issue_codes=[])
    now = datetime.now(timezone.utc)
    with factory.begin() as session:
        job = claim_review_upload(session, capture=True, now=now)
        assert job is not None and job.capture_attempt_count == 1 and job.attempt_count == 0
        job_id = job.id
    with factory() as session:
        assert session.get(ReviewPdfUpload, job_id).snapshot_path is None
        assert claim_review_upload(session, capture=True, now=now) is None
    with factory.begin() as session:
        mark_review_upload_captured(session, job_id, tmp_path / "snapshot.pdf", "a" * 64, now=now)
    with factory.begin() as session:
        job = claim_review_upload(session, now=now)
        assert job is not None and job.attempt_count == 1
        retry_review_upload(session, job_id, "temporary", now=now, base_delay_seconds=10)
    with factory() as session:
        row = session.get(ReviewPdfUpload, job_id)
        assert row.status == "retry" and row.last_error == "temporary"
        assert row.next_attempt_at.replace(tzinfo=timezone.utc) == now + timedelta(seconds=10)
        assert claim_review_upload(session, now=now) is None
    with factory.begin() as session:
        job = claim_review_upload(session, now=now + timedelta(seconds=10))
        assert job is not None and job.attempt_count == 2
        mark_review_upload_uploaded(session, job_id, now=now + timedelta(seconds=10))
    with factory() as session:
        assert session.get(ReviewPdfUpload, job_id).status == "uploaded"


def test_path_hold_released_after_capture_for_prepared_action(db, tmp_path):
    factory, action_id = db
    path = tmp_path / "fixed.pdf"
    now = datetime.now(timezone.utc)
    with factory.begin() as session:
        enqueue_review_upload(session, order_action_id=action_id, source_path=path,
                              remote_name="fixed.pdf", sha256=None, change_codes=[], issue_codes=[])
    with factory() as session:
        assert print_path_has_review_hold(session, path)
    with factory.begin() as session:
        job = session.query(ReviewPdfUpload).one()
        mark_review_upload_captured(session, job.id, tmp_path / "copy.pdf", "b" * 64, now=now)
    with factory() as session:
        assert not print_path_has_review_hold(session, path)




def test_older_snapshot_does_not_release_a_new_reservation_for_same_path(db, tmp_path):
    factory, action_id = db
    path = tmp_path / "fixed.pdf"
    with factory.begin() as session:
        enqueue_review_upload(session, order_action_id=action_id, source_path=path,
                              remote_name=path.name, sha256=None, change_codes=[501], issue_codes=[])
        session.flush()
        first = session.scalar(select(ReviewPdfUpload))
        mark_review_upload_captured(session, first.id, tmp_path / "copy.pdf", "b" * 64)
        second = OrderAction(
            order_result_id=session.get(OrderAction, action_id).order_result_id, action="print", status="prepared"
        )
        session.add(second)
        session.flush()
        enqueue_review_upload(session, order_action_id=second.id, source_path=path,
                              remote_name=path.name, sha256=None, change_codes=[101], issue_codes=[])
    with factory() as session:
        assert print_path_has_review_hold(session, path)
