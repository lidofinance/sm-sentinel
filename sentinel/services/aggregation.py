import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime

from sentinel.app.chain_state import BufferedEvent, ChainState
from sentinel.metrics.aggregation import AggregationMetricsMiddleware
from sentinel.metrics.registry import DEFAULT_METRICS
from sentinel.models import Block, Event, EventNotification
from sentinel.modules.aggregation import AggregationWindow, EventAggregator

DEFAULT_AGGREGATION_METRICS = AggregationMetricsMiddleware(DEFAULT_METRICS.aggregation)
logger = logging.getLogger(__name__)


def _details(window: AggregationWindow) -> dict:
    key = window.aggregation_key
    return {
        "aggregation_group": window.group,
        "aggregation_key": {"kind": key.kind, "value": key.value},
        "window_start_block": window.start_block,
        "window_end_block": window.end_block,
    }


class EventProcessor:
    """Persist keyed events and checkpoint a range only after successful handoff."""

    def __init__(
        self,
        *,
        state: ChainState,
        process_event: Callable[[Event], Awaitable[None]],
        digests: dict[str, str],
        emit_notification: Callable[[EventNotification], Awaitable[None]],
        aggregators: tuple[EventAggregator, ...],
        metrics: AggregationMetricsMiddleware = DEFAULT_AGGREGATION_METRICS,
    ) -> None:
        self._state = state
        self._process_event = process_event
        self.digests = digests
        self._emit_notification = emit_notification
        self._metrics = metrics
        self._by_group = {a.group.name: a for a in aggregators}
        self._by_event = {name: a for a in aggregators for name in a.event_names}

    async def handle_events(self, events: Sequence[Event]) -> None:
        pending = []
        for event in events:
            await self._process_event(event)
            if name := self.digests.get(event.event):
                pending.append(BufferedEvent(event, name))
            elif aggregator := self._by_event.get(event.event):
                window = aggregator.window_for(event)
                pending.append(BufferedEvent(event, window.group, window))
            else:
                await self._emit_notification(EventNotification.from_event(event))
        await self._state.append(pending)
        for event in events:
            logger.info(
                "Event processed",
                extra={
                    "event_name": event.event,
                    "block": event.block,
                    "transaction_index": event.transaction_index,
                    "log_index": event.log_index,
                },
            )

    async def flush_digest(
        self, name: str, block: int, scheduled_for: datetime | None = None
    ) -> int:
        ready, ids = await self._state.digest(name, block)
        if ready:
            await self._emit_notification(EventNotification(ready))
        await self._state.complete_digest(ids, scheduled_for)
        logger.info(
            "Digest flushed", extra={"through_block": block, "source_event_count": len(ready)}
        )
        return int(bool(ready))

    async def resume_pending(self) -> None:
        block = self._state.processed_block
        if block is not None and self._state.pending_windows:
            await self.handle_block(Block(block))

    async def handle_block(self, block: Block) -> None:
        consumed: list[int] = []
        for window, ids in await self._state.ready_windows(block.number):
            aggregator = self._by_group.get(window.group)
            if aggregator is None:
                logger.warning(
                    "Discarding aggregation window without registered aggregator",
                    extra=_details(window),
                )
            else:
                await self._metrics.run(
                    window.group,
                    lambda window=window, aggregator=aggregator: self._flush(
                        window, aggregator, block.number
                    ),
                )
            consumed.extend(ids)
        await self._state.checkpoint(block.number, consumed)

    async def _flush(
        self, window: AggregationWindow, aggregator: EventAggregator, block: int
    ) -> int:
        notifications = aggregator.aggregate(window.events)
        for notification in notifications:
            await self._emit_notification(notification)
        logger.info(
            "Aggregation flushed",
            extra={
                **_details(window),
                "processed_block": block,
                "source_event_count": len(window.events),
                "notification_count": len(notifications),
            },
        )
        return len(notifications)
