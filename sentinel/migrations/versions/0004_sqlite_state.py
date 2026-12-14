"""Store subscriptions, chain progress and buffered events in SQLite."""

import sqlalchemy as sa
from alembic import op
from alembic.util import CommandError

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Only startup has verified the RPC module and the numeric Telegram bot ID.
    config = op.get_context().config
    if config is None or "bot_id" not in config.attributes:
        raise CommandError("Start Sentinel to apply revision 0004 with the verified bot identity")

    from sentinel.migrations.legacy_0004 import migrate

    identity = config.attributes["identity"]
    bot_id = config.attributes["bot_id"]
    op.add_column("runtime_identity", sa.Column("bot_id", sa.Integer()))
    op.get_bind().execute(
        sa.text(
            "INSERT INTO runtime_identity (id, chain_id, module_address, module_type, bot_id) "
            "VALUES (1, :chain_id, :module_address, :module_type, :bot_id) "
            "ON CONFLICT(id) DO UPDATE SET bot_id=excluded.bot_id"
        ),
        dict(
            chain_id=str(identity.chain_id),
            module_address=identity.module_address,
            module_type=identity.module_type.value,
            bot_id=bot_id,
        ),
    )
    op.create_table(
        "chats",
        sa.Column("chat_id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("kind", sa.String()),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("dry_run_enabled", sa.Boolean(), nullable=False),
    )
    op.create_table(
        "subscriptions",
        sa.Column("chat_id", sa.Integer(), sa.ForeignKey("chats.chat_id"), primary_key=True),
        sa.Column("operator_id", sa.String(), primary_key=True),
    )
    op.create_index("subscriptions_operator", "subscriptions", ["operator_id", "chat_id"])
    op.create_table(
        "chain_state",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("block", sa.Integer()),
        sa.Column("digest_completed_at", sa.Integer()),
        sa.CheckConstraint("id = 1", name="chain_state_singleton"),
    )
    op.execute("INSERT INTO chain_state (id) VALUES (1)")
    op.create_table(
        "pending_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("buffer", sa.String(), nullable=False),
        sa.Column("key_kind", sa.String()),
        sa.Column("key_value", sa.String()),
        sa.Column("window_start", sa.Integer()),
        sa.Column("window_end", sa.Integer()),
        sa.Column("event", sa.String(), nullable=False),
        sa.Column("args", sa.JSON(), nullable=False),
        sa.Column("address", sa.String(), nullable=False),
        sa.Column("tx", sa.LargeBinary(), nullable=False),
        sa.Column("block", sa.Integer(), nullable=False),
        sa.Column("transaction_index", sa.Integer(), nullable=False),
        sa.Column("log_index", sa.Integer(), nullable=False),
        sa.UniqueConstraint("buffer", "address", "tx", "log_index", name="pending_log"),
        sqlite_autoincrement=True,
    )
    op.create_index(
        "pending_digest", "pending_events", ["buffer", "block", "transaction_index", "log_index"]
    )
    op.create_index(
        "pending_due",
        "pending_events",
        ["window_end", "window_start", "buffer", "key_kind", "key_value"],
    )
    op.run_async(migrate, identity)


def downgrade() -> None:
    op.drop_table("pending_events")
    op.drop_table("chain_state")
    op.drop_table("subscriptions")
    op.drop_table("chats")
    with op.batch_alter_table("runtime_identity") as batch:
        batch.drop_column("bot_id")
