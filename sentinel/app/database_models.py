"""Shared SQLite schema. Runtime and domain objects are not ORM entities."""

from typing import Any

from sqlalchemy import JSON, CheckConstraint, Float, ForeignKey, Index, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class RuntimeIdentityRow(Base):
    __tablename__ = "runtime_identity"
    __table_args__ = (CheckConstraint("id = 1", name="runtime_identity_singleton"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    chain_id: Mapped[str]
    module_address: Mapped[str]
    module_type: Mapped[str]
    bot_id: Mapped[int | None]  # NULL only until a pre-0004 installation is adopted.


class ChatMigrationRow(Base):
    __tablename__ = "chat_migrations"

    id: Mapped[int] = mapped_column(primary_key=True)
    old_chat_id: Mapped[int] = mapped_column(unique=True)
    new_chat_id: Mapped[int]


class AlertmanagerPreferenceRow(Base):
    __tablename__ = "alertmanager_preferences"
    __table_args__ = (Index("alertmanager_preferences_source", "source_id", "chat_id"),)

    chat_id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[str] = mapped_column(primary_key=True)
    enabled: Mapped[bool]


class AlertmanagerRequestRow(Base):
    __tablename__ = "alertmanager_requests"

    source_id: Mapped[str] = mapped_column(primary_key=True)
    digest: Mapped[str] = mapped_column(primary_key=True)
    expires_at: Mapped[float] = mapped_column(Float)


class AlertmanagerDeliveryRow(Base):
    __tablename__ = "alertmanager_deliveries"
    __table_args__ = (
        Index("alertmanager_deliveries_request", "source_id", "request_digest"),
        Index("alertmanager_deliveries_source", "source_id", "id"),
        Index("alertmanager_deliveries_chat", "chat_id", "id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[str]
    request_digest: Mapped[str]
    node_operator_id: Mapped[str]
    chat_id: Mapped[int]
    message: Mapped[str]
    enqueued_at: Mapped[float] = mapped_column(Float)


class ChatRow(Base):
    __tablename__ = "chats"

    chat_id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    kind: Mapped[str | None]  # Unknown for inactive chats imported from PTB.
    active: Mapped[bool]
    dry_run_enabled: Mapped[bool] = mapped_column(default=False)


class SubscriptionRow(Base):
    __tablename__ = "subscriptions"
    __table_args__ = (Index("subscriptions_operator", "operator_id", "chat_id"),)

    chat_id: Mapped[int] = mapped_column(ForeignKey("chats.chat_id"), primary_key=True)
    operator_id: Mapped[str] = mapped_column(primary_key=True)


class ChainStateRow(Base):
    __tablename__ = "chain_state"
    __table_args__ = (CheckConstraint("id = 1", name="chain_state_singleton"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    block: Mapped[int | None]
    digest_completed_at: Mapped[int | None]  # UTC epoch seconds


class PendingEventRow(Base):
    __tablename__ = "pending_events"
    __table_args__ = (
        UniqueConstraint("buffer", "address", "tx", "log_index", name="pending_log"),
        Index("pending_digest", "buffer", "block", "transaction_index", "log_index"),
        Index("pending_due", "window_end", "window_start", "buffer", "key_kind", "key_value"),
        {"sqlite_autoincrement": True},  # Never reuse a snapshot ID after handoff.
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    buffer: Mapped[str]
    key_kind: Mapped[str | None]
    key_value: Mapped[str | None]
    window_start: Mapped[int | None]
    window_end: Mapped[int | None]
    event: Mapped[str]
    args: Mapped[dict[str, Any]] = mapped_column(JSON)
    address: Mapped[str]
    tx: Mapped[bytes]
    block: Mapped[int]
    transaction_index: Mapped[int]
    log_index: Mapped[int]
