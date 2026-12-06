"""Durable queue for corrected review PDF uploads.

Revision ID: 0007_review_pdf_uploads
Revises: 0006_pitstop_fix_baseline
"""
from alembic import op
import sqlalchemy as sa

revision = "0007_review_pdf_uploads"
down_revision = "0006_pitstop_fix_baseline"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if "review_pdf_uploads" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "review_pdf_uploads",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("order_action_id", sa.Integer(), sa.ForeignKey("order_actions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("pdf_revision_id", sa.Integer(), sa.ForeignKey("pdf_revisions.id", ondelete="SET NULL")),
        sa.Column("source_path", sa.Text(), nullable=False),
        sa.Column("snapshot_path", sa.Text()),
        sa.Column("remote_name", sa.String(512), nullable=False),
        sa.Column("sha256", sa.String(64)),
        sa.Column("change_codes_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("issue_codes_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("capture_attempt_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.Column("last_error", sa.Text()),
        sa.Column("uploaded_at", sa.DateTime(timezone=True)),
    )
    op.create_index("uq_review_pdf_uploads_order_action", "review_pdf_uploads", ["order_action_id"], unique=True)
    op.create_index("ix_review_pdf_uploads_status", "review_pdf_uploads", ["status"])
    op.create_index("ix_review_pdf_uploads_next_attempt_at", "review_pdf_uploads", ["next_attempt_at"])
    op.create_index("ix_review_pdf_uploads_source_path", "review_pdf_uploads", ["source_path"])
    op.create_index("ix_review_pdf_uploads_pdf_revision_id", "review_pdf_uploads", ["pdf_revision_id"])
    op.create_index("ix_review_pdf_uploads_ready", "review_pdf_uploads", ["status", "next_attempt_at"])


def downgrade() -> None:
    if "review_pdf_uploads" not in sa.inspect(op.get_bind()).get_table_names():
        return
    op.drop_table("review_pdf_uploads")
