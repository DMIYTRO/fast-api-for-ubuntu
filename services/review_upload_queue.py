"""Durable queue primitives for corrected PDF uploads."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from sqlalchemy import select
from sqlalchemy.orm import Session

from server.models import OrderAction, ReviewPdfUpload, uuid_hex


def _now() -> datetime:
    return datetime.now(timezone.utc)


def enqueue_review_upload(
    session: Session, *, order_action_id: int, source_path: Path,
    remote_name: str, sha256: str | None, change_codes: list[int],
    issue_codes: list[str], pdf_revision_id: int | None = None,
) -> None:
    """Reserve one source path for an action; idempotent by action ID."""
    existing = session.scalar(select(ReviewPdfUpload).where(
        ReviewPdfUpload.order_action_id == order_action_id
    ))
    if existing is not None:
        if (existing.source_path != str(source_path) or existing.remote_name != remote_name
                or existing.sha256 != sha256):
            raise ValueError("Review PDF upload already reserved with different metadata")
        return
    now = _now()
    session.add(ReviewPdfUpload(
        id=uuid_hex(), order_action_id=order_action_id,
        pdf_revision_id=pdf_revision_id,
        source_path=str(source_path), remote_name=remote_name, sha256=sha256,
        change_codes_json=json.dumps(change_codes),
        issue_codes_json=json.dumps(issue_codes), status="pending",
        created_at=now, updated_at=now, next_attempt_at=now,
    ))


def print_path_has_review_hold(session: Session, path: Path) -> bool:
    """Whether the path is reserved by a pending action or a ready upload."""
    rows = session.execute(
        select(ReviewPdfUpload.status, OrderAction.status, ReviewPdfUpload.created_at)
        .join(OrderAction, OrderAction.id == ReviewPdfUpload.order_action_id)
        .where(ReviewPdfUpload.source_path == str(path))
    ).all()
    now = _now()
    return any(
        (action_status == "pending" and created_at is not None and created_at.replace(tzinfo=timezone.utc) >= now - timedelta(hours=1))
        or (action_status == "prepared" and status in {"pending", "retry", "uploading"}
            and not _has_snapshot(session, path))
        for status, action_status, created_at in rows
    )


def _has_snapshot(session: Session, path: Path) -> bool:
    return session.scalar(select(ReviewPdfUpload.id).where(
        ReviewPdfUpload.source_path == str(path),
        ReviewPdfUpload.snapshot_path.is_not(None),
    ).limit(1)) is not None


def claim_review_upload(
    session: Session, *, capture: bool = False, lease_seconds: int = 300,
    now: datetime | None = None,
) -> ReviewPdfUpload | None:
    """Claim one eligible row with a lease; network work occurs after commit."""
    now = now or _now()
    stmt = (
        select(ReviewPdfUpload)
        .join(OrderAction, OrderAction.id == ReviewPdfUpload.order_action_id)
        .where(OrderAction.status == "prepared")
        .where(ReviewPdfUpload.status.in_(("pending", "retry", "uploading")))
        .where(ReviewPdfUpload.next_attempt_at <= now + timedelta(seconds=1))
        .where((ReviewPdfUpload.lease_until.is_(None)) | (ReviewPdfUpload.lease_until <= now))
        .where(ReviewPdfUpload.snapshot_path.is_(None) if capture else ReviewPdfUpload.snapshot_path.is_not(None))
        .order_by(ReviewPdfUpload.created_at, ReviewPdfUpload.id)
        .limit(1)
    )
    row = session.scalar(stmt)
    if row is None:
        return None
    row.status = "uploading"
    if capture:
        row.capture_attempt_count += 1
    else:
        row.attempt_count += 1
    row.lease_until = now + timedelta(seconds=lease_seconds)
    row.updated_at = now
    session.flush()
    return row


def mark_review_upload_captured(
    session: Session, job_id: str, snapshot_path: Path, sha256: str,
    *, now: datetime | None = None,
) -> None:
    now = now or _now()
    row = session.get(ReviewPdfUpload, job_id)
    if row is None:
        raise KeyError(job_id)
    row.snapshot_path = str(snapshot_path)
    row.sha256 = sha256
    row.status, row.lease_until = "pending", None
    row.next_attempt_at = now
    row.updated_at = now


def mark_review_upload_uploaded(session: Session, job_id: str, *, now: datetime | None = None) -> None:
    now = now or _now()
    row = session.get(ReviewPdfUpload, job_id)
    if row is None:
        raise KeyError(job_id)
    row.status, row.uploaded_at, row.updated_at = "uploaded", now, now
    row.lease_until = None
    row.last_error = None


def retry_review_upload(
    session: Session, job_id: str, error: str, *, now: datetime | None = None,
    base_delay_seconds: int = 30, max_delay_seconds: int = 3600,
) -> None:
    now = now or _now()
    row = session.get(ReviewPdfUpload, job_id)
    if row is None:
        raise KeyError(job_id)
    delay = min(max_delay_seconds, base_delay_seconds * (2 ** max(0, row.attempt_count - 1)))
    row.status, row.last_error = "retry", error
    row.next_attempt_at = now + timedelta(seconds=delay)
    row.lease_until, row.updated_at = None, now


def block_review_upload(session: Session, job_id: str, error: str, *, now: datetime | None = None) -> None:
    now = now or _now()
    row = session.get(ReviewPdfUpload, job_id)
    if row is None:
        raise KeyError(job_id)
    row.status, row.last_error = "blocked", error
    row.lease_until, row.updated_at = None, now
