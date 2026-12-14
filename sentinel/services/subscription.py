import asyncio
import logging
import signal
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from web3 import AsyncWeb3

from sentinel.app.health import HealthState
from sentinel.config import Config
from sentinel.metrics.registry import DEFAULT_METRICS
from sentinel.models import EventNotification
from sentinel.rpc import Subscription
from sentinel.rpc_provider import RpcAvailabilityError
from sentinel.services.aggregation import EventProcessor

logger = logging.getLogger(__name__)
logging.getLogger("web3.providers.WebSocketProvider").setLevel(logging.WARNING)
RPC_RECOVERY_RETRY_SECONDS = 1.0

if TYPE_CHECKING:
    from asyncio import AbstractEventLoop

    from sentinel.app.chain_state import ChainState
    from sentinel.modules.base import BaseModuleAdapter
    from sentinel.modules.event_engine import EventMessageEngineBase


def _resolve_backfill_start_block(
    configured_block: int | None,
    persisted_block: int | None,
) -> int:
    if configured_block is not None:
        return configured_block
    return 0 if persisted_block is None else persisted_block + 1


@dataclass(frozen=True, slots=True)
class ModuleRuntime:
    module_adapter: "BaseModuleAdapter"
    raw_subscription: Subscription
    event_messages: "EventMessageEngineBase"
    processor: EventProcessor


def build_module_runtime(
    w3,
    *,
    health: HealthState,
    module_adapter: "BaseModuleAdapter",
    state: "ChainState",
    emit_notification: Callable[[EventNotification], Awaitable[None]],
    backfill_w3=None,
) -> ModuleRuntime:
    raw_subscription = Subscription(
        w3,
        health=health,
        backfill_w3=backfill_w3,
        module_adapter=module_adapter,
    )

    event_messages = module_adapter.build_event_messages()
    processor = EventProcessor(
        state=state,
        module_adapter=module_adapter,
        emit_notification=emit_notification,
    )
    raw_subscription.add_event_consumer(processor)
    raw_subscription.add_block_consumer(processor)
    return ModuleRuntime(module_adapter, raw_subscription, event_messages, processor)


class ModuleRuntimeSupervisor:
    """Own and replace the module-specific subscription runtime."""

    def __init__(
        self,
        subscription_w3_factory: Callable[[], AsyncWeb3],
        *,
        config: Config,
        health: HealthState,
        module_adapter: "BaseModuleAdapter",
        state: "ChainState",
        emit_notification: Callable[[EventNotification], Awaitable[None]],
        backfill_w3=None,
    ) -> None:
        self._subscription_w3_factory = subscription_w3_factory
        self._backfill_w3 = backfill_w3
        self.cfg = config
        self._health = health
        self._state = state
        self._emit_notification = emit_notification
        self._shutdown = asyncio.Event()
        self._ready = asyncio.Event()
        self._initial_sync = True
        self.module_runtime = self._new_module_runtime(module_adapter)

    def _new_module_runtime(self, module_adapter: "BaseModuleAdapter") -> ModuleRuntime:
        return build_module_runtime(
            self._subscription_w3_factory(),
            health=self._health,
            backfill_w3=self._backfill_w3,
            module_adapter=module_adapter,
            state=self._state,
            emit_notification=self._emit_notification,
        )

    @property
    def raw_subscription(self) -> Subscription:
        return self.module_runtime.raw_subscription

    @property
    def event_messages(self) -> "EventMessageEngineBase":
        return self.module_runtime.event_messages

    async def flush_digest(self, name: str, through_block: int, scheduled_for: datetime) -> int:
        return await self.module_runtime.processor.flush_digest(name, through_block, scheduled_for)

    @property
    def digest_names(self) -> frozenset[str]:
        return self.module_runtime.processor.digest_names

    def setup_signal_handlers(self, loop: "AbstractEventLoop") -> None:
        loop.add_signal_handler(signal.SIGINT, self._signal_handler, loop)
        loop.add_signal_handler(signal.SIGTERM, self._signal_handler, loop)

    def _signal_handler(self, loop: "AbstractEventLoop") -> None:
        logger.info("Signal received, shutting down...")
        self.request_shutdown()
        loop.create_task(self.raw_subscription.stop())

    async def subscribe(self) -> None:
        """One listener and one replay per connection, including the initial startup."""
        start = _resolve_backfill_start_block(self.cfg.block_from, self._state.processed_block)
        self._health.mark_catchup_started()
        while not self._shutdown.is_set():
            previous = self._state.processed_block
            await self.module_runtime.processor.resume_pending()
            try:
                await self._listen(start)
                reason = "listener_stopped"
            except RpcAvailabilityError:
                reason = "rpc_disconnect"
            if self._shutdown.is_set():
                return

            synced = self._ready.is_set()
            self._ready.clear()
            self._health.mark_catchup_started()
            await self.raw_subscription.abort()
            # A cancelled SQLite operation may already have committed. Resume from disk.
            await self._state.load()
            if synced or self._state.processed_block != previous:
                start = _resolve_backfill_start_block(None, self._state.processed_block)
            logger.warning("RPC connection lost. Resuming subscription from block %s", start)
            DEFAULT_METRICS.chain.subscription_recovered(reason)
            await asyncio.sleep(RPC_RECOVERY_RETRY_SECONDS)
            if not self._shutdown.is_set():
                self.module_runtime = self._new_module_runtime(self.module_runtime.module_adapter)

    async def _listen(self, start: int) -> None:
        raw = self.raw_subscription
        raw.buffer_live()
        listener = asyncio.create_task(raw.subscribe())
        replay = asyncio.create_task(self._synchronize(start))
        stopping = asyncio.create_task(self._shutdown.wait())
        tasks = {listener, replay, stopping}
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if replay in done:
                await replay
                if not listener.done() and not self._shutdown.is_set():
                    self._health.mark_catchup_complete()
                    self._ready.set()
                    await asyncio.wait({listener, stopping}, return_when=asyncio.FIRST_COMPLETED)
            if listener.done():
                await listener
        finally:
            # Stop the old replay before a replacement can write a checkpoint.
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if self._shutdown.is_set():
                await raw.stop()

    async def _synchronize(self, start: int) -> None:
        raw = self.raw_subscription
        await raw.wait_until_subscribed(timeout=None)
        if start:
            # Long backfills should not trip the startup probe. Readiness still waits.
            self._health.mark_startup_complete()
        head = await raw.get_block_number()
        if self._initial_sync:
            # Normal replay already updates the adapter from start through head.
            through = min(start - 1, head) if start else head
            snapshot = self.module_runtime.module_adapter.operator_snapshot_block
            if snapshot is not None and snapshot < through:
                events = await raw.fetch_events(snapshot + 1, through)
                if events:
                    await self.module_runtime.processor.handle_events(events, state_only=True)
        if start == 0:
            checkpoint = max(head - 1, 0)
            await self._state.checkpoint(checkpoint, initial=True)
            logger.info("Initial checkpoint established at block %s", checkpoint)
            await raw.resume_live()
        else:
            await raw.replay_blocks(start, end_block=head, suppress_live_events_until=head)
        self._initial_sync = False

    async def wait_until_subscribed(self, *, timeout: float | None = None) -> None:
        """Wait through connection replacements until the replay has finished."""
        await asyncio.wait_for(self._ready.wait(), timeout=timeout)
        if self._shutdown.is_set():
            raise asyncio.CancelledError

    def request_shutdown(self) -> None:
        self._shutdown.set()
        self._ready.set()  # Release jobs waiting for a replay that will no longer complete.
        self.raw_subscription.request_shutdown()

    async def close(self) -> None:
        self.request_shutdown()
        await self.raw_subscription.stop()
        if self._backfill_w3 is not None and hasattr(self._backfill_w3.provider, "disconnect"):
            with suppress(Exception):
                await self._backfill_w3.provider.disconnect()
