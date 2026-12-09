"""Preserve existing Alertmanager opt-outs as explicit source settings.

Revision ID: 0003
Revises: 0002
"""

from alembic import op
import sqlalchemy as sa

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "alertmanager_preferences",
        sa.Column("chat_id", sa.Integer(), primary_key=True),
        sa.Column("source_id", sa.String(), primary_key=True),
        sa.Column("enabled", sa.Boolean(), nullable=False),
    )
    op.execute(
        "INSERT INTO alertmanager_preferences (chat_id, source_id, enabled) "
        "SELECT user_id, source_id, 0 FROM alertmanager_disabled_sources"
    )
    op.create_index(
        "alertmanager_preferences_source", "alertmanager_preferences", ["source_id", "chat_id"]
    )
    op.drop_table("alertmanager_disabled_sources")


def downgrade() -> None:
    op.create_table(
        "alertmanager_disabled_sources",
        sa.Column("user_id", sa.Integer(), primary_key=True),
        sa.Column("source_id", sa.String(), primary_key=True),
    )
    op.execute(
        "INSERT INTO alertmanager_disabled_sources (user_id, source_id) "
        "SELECT chat_id, source_id FROM alertmanager_preferences WHERE enabled = 0"
    )
    op.create_index(
        "alertmanager_disabled_sources_source",
        "alertmanager_disabled_sources",
        ["source_id", "user_id"],
    )
    op.drop_table("alertmanager_preferences")
