"""Alertmanager repositories use the caller's session and transaction."""

from dataclasses import dataclass

from sqlalchemy import delete, func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from sentinel.app.database_models import (
    AlertmanagerDeliveryRow,
    AlertmanagerPreferenceRow,
    AlertmanagerRequestRow,
    ChatRow,
    SubscriptionRow,
)

REQUEST_DEDUP_SECONDS = 60
MAX_PENDING_DELIVERIES = 10_000
MAX_PENDING_PER_SOURCE = 1000


_HAS_DELIVERIES = (
    select(AlertmanagerDeliveryRow.id)
    .where(
        AlertmanagerDeliveryRow.source_id == AlertmanagerRequestRow.source_id,
        AlertmanagerDeliveryRow.request_digest == AlertmanagerRequestRow.digest,
    )
    .exists()
)


class AlertmanagerOutboxFull(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class PendingAlertDelivery:
    id: int
    source_id: str
    node_operator_id: str
    chat_id: int
    message: str
    subscribed: bool
    source_enabled: bool | None


@dataclass
class AlertmanagerOutbox:
    _session: AsyncSession

    async def pending_count(self) -> int:
        return await self._session.scalar(select(func.count(AlertmanagerDeliveryRow.id))) or 0

    async def pending_for_source(self, source_id: str) -> int:
        return (
            await self._session.scalar(
                select(func.count(AlertmanagerDeliveryRow.id)).where(
                    AlertmanagerDeliveryRow.source_id == source_id
                )
            )
            or 0
        )

    async def has_receipt(self, source_id: str, digest: str, *, now: float) -> bool:
        return (
            await self._session.scalar(
                select(AlertmanagerRequestRow.source_id).where(
                    AlertmanagerRequestRow.source_id == source_id,
                    AlertmanagerRequestRow.digest == digest,
                    (AlertmanagerRequestRow.expires_at > now) | _HAS_DELIVERIES,
                )
            )
            is not None
        )

    async def queue_state(self) -> list[tuple[str, int, float]]:
        rows = await self._session.execute(
            select(
                AlertmanagerDeliveryRow.source_id,
                func.count(AlertmanagerDeliveryRow.id),
                func.min(AlertmanagerDeliveryRow.enqueued_at),
            ).group_by(AlertmanagerDeliveryRow.source_id)
        )
        return [(source, count, oldest) for source, count, oldest in rows]

    async def enqueue_new(
        self, source_id: str, digest: str, deliveries: list[tuple[str, int, str]], *, now: float
    ) -> None:
        """Enqueue after has_receipt returned False in the same write transaction.

        The caller retains the SQLite writer reservation from deduplication through this insert.
        """
        await self._session.execute(
            delete(AlertmanagerRequestRow).where(
                AlertmanagerRequestRow.expires_at <= now,
                ~_HAS_DELIVERIES,
            )
        )
        if await self.pending_count() + len(deliveries) > MAX_PENDING_DELIVERIES:
            raise AlertmanagerOutboxFull("Alertmanager delivery queue is full")
        if await self.pending_for_source(source_id) + len(deliveries) > MAX_PENDING_PER_SOURCE:
            raise AlertmanagerOutboxFull("Source delivery queue is full")
        await self._session.execute(
            insert(AlertmanagerRequestRow).values(
                source_id=source_id,
                digest=digest,
                expires_at=now + REQUEST_DEDUP_SECONDS,
            )
        )
        if deliveries:
            await self._session.execute(
                insert(AlertmanagerDeliveryRow),
                [
                    dict(
                        source_id=source_id,
                        request_digest=digest,
                        node_operator_id=operator_id,
                        chat_id=chat_id,
                        message=message,
                        enqueued_at=now,
                    )
                    for operator_id, chat_id, message in deliveries
                ],
            )

    async def next_pending(self, *, source_ids: frozenset[str]) -> PendingAlertDelivery | None:
        if not source_ids:
            return None
        delivery = AlertmanagerDeliveryRow
        subscribed = (
            select(SubscriptionRow.chat_id)
            .join(ChatRow)
            .where(
                ChatRow.active,
                ChatRow.chat_id == delivery.chat_id,
                SubscriptionRow.operator_id == delivery.node_operator_id,
            )
            .exists()
        )
        preference = (
            select(AlertmanagerPreferenceRow.enabled)
            .where(
                AlertmanagerPreferenceRow.chat_id == delivery.chat_id,
                AlertmanagerPreferenceRow.source_id == delivery.source_id,
            )
            .scalar_subquery()
        )
        result = await self._session.execute(
            select(delivery, subscribed, preference)
            .where(delivery.source_id.in_(source_ids))
            .order_by(delivery.id)
            .limit(1)
        )
        if (pending := result.one_or_none()) is None:
            return None
        row, active, enabled = pending
        return PendingAlertDelivery(
            row.id, row.source_id, row.node_operator_id, row.chat_id, row.message, active, enabled
        )

    async def complete(self, delivery: PendingAlertDelivery) -> None:
        await self._session.execute(
            delete(AlertmanagerDeliveryRow).where(
                AlertmanagerDeliveryRow.id == delivery.id,
                AlertmanagerDeliveryRow.chat_id == delivery.chat_id,
            )
        )
