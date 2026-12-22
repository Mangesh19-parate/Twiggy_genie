"""Add extra_allergens column to chat_sessions.

Revision ID: 0002_chat_session_allergens
Revises: 0001_initial
Create Date: 2026-12-22
"""

from alembic import op

revision = "0002_chat_session_allergens"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "alter table app.chat_sessions "
        "add column if not exists extra_allergens text[] not null default '{}'"
    )


def downgrade() -> None:
    op.execute(
        "alter table app.chat_sessions drop column if exists extra_allergens"
    )
