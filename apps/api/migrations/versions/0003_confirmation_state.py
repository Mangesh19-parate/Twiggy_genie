"""Add confirmation_stage and pending_cart_version to chat_sessions.

Revision ID: 0003_confirmation_state
Revises: 0002_chat_session_allergens
Create Date: 2026-12-24
"""

from alembic import op

revision = "0003_confirmation_state"
down_revision = "0002_chat_session_allergens"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "alter table app.chat_sessions "
        "add column if not exists confirmation_stage text "
        "check (confirmation_stage in "
        "('PREVIEW_READY','AWAITING_SECOND_CONFIRMATION','PLACED'))"
    )
    op.execute(
        "alter table app.chat_sessions "
        "add column if not exists pending_cart_version int"
    )


def downgrade() -> None:
    op.execute(
        "alter table app.chat_sessions drop column if exists pending_cart_version"
    )
    op.execute(
        "alter table app.chat_sessions drop column if exists confirmation_stage"
    )
