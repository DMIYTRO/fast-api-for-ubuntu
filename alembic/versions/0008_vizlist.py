"""Vizlist settings and transfer journal."""
import sqlalchemy as sa
from alembic import op

revision = "0008_vizlist"
down_revision = "0007_review_pdf_uploads"
branch_labels = depends_on = None


def upgrade() -> None:
    if not sa.inspect(op.get_bind()).has_table("vizlist_records"):
        op.create_table("vizlist_records",
            sa.Column("id", sa.String(80), primary_key=True),
            sa.Column("status", sa.String(20), nullable=False, index=True),
            sa.Column("updated", sa.Float, nullable=False),
            sa.Column("payload", sa.Text, nullable=False))


def downgrade() -> None:
    op.drop_table("vizlist_records")
