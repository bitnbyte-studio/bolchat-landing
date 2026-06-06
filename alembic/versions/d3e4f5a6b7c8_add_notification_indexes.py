"""add notification indexes

Revision ID: d3e4f5a6b7c8
Revises: c2d3e4f5a6b7
Create Date: 2026-06-02

"""

from alembic import op

revision = "d3e4f5a6b7c8"
down_revision = "c2d3e4f5a6b7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_notifications_org_created",
        "notifications",
        ["org_id", "created_at"],
    )
    op.create_index(
        "ix_notifications_org_unread",
        "notifications",
        ["org_id"],
        postgresql_where="read_at IS NULL",
    )


def downgrade() -> None:
    op.drop_index("ix_notifications_org_unread", table_name="notifications")
    op.drop_index("ix_notifications_org_created", table_name="notifications")
