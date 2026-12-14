import asyncio
from dataclasses import replace
from datetime import UTC, datetime, time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from hexbytes import HexBytes
from sentinel.app.chain_state import BufferedEvent, ChainState
from sentinel.app.chats import Subscriptions
from sentinel.app.health import HealthState
from sentinel.app.telegram_adapters import (
    TelegramNotificationHandler,
    TelegramNotificationSink,
)
from sentinel.chain import SharedChainConnection
from sentinel.config import Config, ExplorerLinks, clear_config, set_config
from sentinel.models import Block, Event, EventHandler, EventNotification
from sentinel.modules.aggregation import (
    AggregationGroup,
    AggregationGroups,
    AggregationKey,
    AggregationWindow,
    DistributionReportAggregator,
    GlobalEventAggregator,
    NodeOperatorEventAggregator,
    OperatorGroupChangeAggregator,
)
from sentinel.modules.base import EventSource
from sentinel.notifications import NotificationPlan
from sentinel.rpc import REPLAY_EVENT_BATCH, Subscription
from sentinel.rpc_provider import (
    RpcEndpointsUnavailable,
    RpcSubscriptionReconnectRequired,
)
from sentinel.services.aggregation import EventProcessor
from sentinel.services.digest import DigestGroups
from sentinel.modules.registry import RegisterEventHandler
from sentinel.services.subscription import (
    ModuleRuntimeSupervisor,
)

DEPOSIT_EVENT = "DepositedSigningKeysCountChanged"
TOTAL_SIGNING_KEYS_COUNT_CHANGED = "TotalSigningKeysCountChanged"


class _FakeEth:
    def contract(self, **kwargs):
        return SimpleNamespace(**kwargs)


class _FakeW3:
    eth = _FakeEth()


class _FakeProvider:
    is_connected = AsyncMock(return_value=True)
    connect = AsyncMock()


class _FakeRawW3:
    provider = _FakeProvider()
    eth = _FakeEth()


class _FakeModuleAdapter:
    def event_sources(self):
        return ()

    event_handlers = {}

    def topic_abis(self):
        return ()


def _make_config() -> Config:
    return Config(
        filestorage_path=".storage",
        token="token",
        web3_socket_providers=("wss://example.invalid",),
        healthcheck_host="0.0.0.0",
        healthcheck_port=8080,
        module_address="0x0000000000000000000000000000000000000001",
        explorers=ExplorerLinks("https://etherscan.io", "https://beaconcha.in"),
        module_ui_url="https://csm.lido.fi",
        block_batch_size=10_000,
        process_blocks_requests_per_second=None,
        block_from=None,
        admin_ids=set(),
        deposit_digest_time=time(9, 0, tzinfo=UTC),
    )


def _make_event(block: int) -> Event:
    return Event(
        event="TestEvent",
        args={"nodeOperatorId": 1},
        block=block,
        tx=HexBytes("0xdeadbeef"),
        address="0x0000000000000000000000000000000000000000",
        log_index=0,
        transaction_index=0,
    )


def _make_signing_keys_event(
    *,
    event_name: str = "TotalSigningKeysCountChanged",
    node_operator_id: int = 1,
    count: int,
    block: int = 123,
    tx: str = "0xdeadbeef",
    log_index: int,
) -> Event:
    count_arg = (
        {"totalKeysCount": count}
        if event_name == "TotalSigningKeysCountChanged"
        else {"depositedKeysCount": count}
    )
    return Event(
        event=event_name,
        args={"nodeOperatorId": node_operator_id} | count_arg,
        block=block,
        tx=HexBytes(tx),
        address="0x0000000000000000000000000000000000000000",
        log_index=log_index,
        transaction_index=0,
    )


def _make_operator_group_event(
    event_name: str,
    *,
    group_id: int = 7,
    block: int = 123,
    log_index: int,
    group_info: dict | None = None,
) -> Event:
    args = {"groupId": group_id}
    if group_info is not None:
        args["groupInfo"] = group_info
    return Event(
        event=event_name,
        args=args,
        block=block,
        tx=HexBytes("0xdeadbeef"),
        address="0x0000000000000000000000000000000000000000",
        log_index=log_index,
        transaction_index=0,
    )


def _make_distribution_event(
    event_name: str,
    *,
    block: int = 123,
    transaction_index: int = 0,
    log_index: int,
    distributed: int = 1,
) -> Event:
    args = {"shares": distributed} if event_name == "ModuleFeeDistributed" else {"logCid": "cid123"}
    return Event(
        event=event_name,
        args=args,
        block=block,
        tx=HexBytes(f"0x{transaction_index + 1:064x}"),
        address="0x0000000000000000000000000000000000000005",
        log_index=log_index,
        transaction_index=transaction_index,
    )


async def _make_context(state: ChainState, block: int) -> SimpleNamespace:
    await state.checkpoint(block)
    return SimpleNamespace(
        runtime=SimpleNamespace(
            database=state.database, subscriptions=Subscriptions(state.database), chain_state=state
        ),
        bot=AsyncMock(),
    )


def _make_notification_handler(event_messages_return=None) -> TelegramNotificationHandler:
    event_messages = SimpleNamespace(
        get_notification_plan=AsyncMock(return_value=event_messages_return),
    )
    return TelegramNotificationHandler(
        SimpleNamespace(),
        lambda: event_messages,
    )


def _make_raw_subscription() -> Subscription:
    set_config(_make_config())
    return Subscription(
        _FakeRawW3(),
        health=HealthState(),
        module_adapter=_FakeModuleAdapter(),
    )


def _make_processing_harness(
    chain_state: ChainState,
    *,
    aggregation_group: AggregationGroup | None = None,
    event_names: frozenset[str] = frozenset({TOTAL_SIGNING_KEYS_COUNT_CHANGED}),
) -> SimpleNamespace:
    sink = SimpleNamespace(emit=AsyncMock())
    aggregators = ()
    if aggregation_group is not None:
        aggregators = (
            NodeOperatorEventAggregator(
                group=aggregation_group,
                event_names=event_names,
            ),
        )
    handlers = {
        "TestEvent": EventHandler("TestEvent", notification=AsyncMock(), update_state=AsyncMock()),
        DEPOSIT_EVENT: EventHandler(
            DEPOSIT_EVENT, notification=AsyncMock(), digest_name=DigestGroups.DEPOSITED_SIGNING_KEYS
        ),
        **{
            name: EventHandler(name, notification=AsyncMock(), aggregation_group=aggregation_group)
            for name in event_names
        },
    }
    adapter = SimpleNamespace(event_handlers=handlers, event_aggregators=lambda: aggregators)
    processor = EventProcessor(
        state=chain_state, module_adapter=adapter, emit_notification=sink.emit
    )
    return SimpleNamespace(sink=sink, adapter=adapter, processor=processor)


@pytest.fixture
def supervisor(chain_state, monkeypatch, fake_contract_addresses):
    from sentinel.app.module_adapter import build_module_adapter_from_addresses

    def connection():
        w3 = _FakeRawW3()
        w3.eth = _FakeEth()
        w3.eth.get_block_number = AsyncMock(return_value=130)
        w3.provider = SimpleNamespace(
            is_connected=AsyncMock(return_value=True), disconnect=AsyncMock()
        )
        w3.subscription_manager = SimpleNamespace(
            subscribe=AsyncMock(),
            handle_subscriptions=AsyncMock(side_effect=asyncio.Event().wait),
            unsubscribe_all=AsyncMock(),
        )
        return w3

    cfg = _make_config()
    set_config(cfg)
    try:
        monkeypatch.setattr("sentinel.services.subscription.RPC_RECOVERY_RETRY_SECONDS", 0)
        w3 = _FakeW3()
        chain = SharedChainConnection(w3)
        yield ModuleRuntimeSupervisor(
            connection,
            config=cfg,
            health=HealthState(),
            module_adapter=build_module_adapter_from_addresses(
                fake_contract_addresses(), w3, cfg.module_ui_url, chain
            ),
            state=chain_state,
            emit_notification=AsyncMock(),
        )
    finally:
        clear_config()


@pytest.mark.parametrize("checkpoint", [None, 0, 123])
async def test_disconnect_before_subscription_resumes_correct_range(
    supervisor, chain_state, monkeypatch, checkpoint
):
    if checkpoint is not None:
        await chain_state.checkpoint(checkpoint)
    original = supervisor.raw_subscription
    original._w3.subscription_manager.subscribe.side_effect = (
        RpcSubscriptionReconnectRequired.listener_stopped()
    )
    replay = AsyncMock()
    monkeypatch.setattr(Subscription, "replay_blocks", replay)
    task = asyncio.create_task(supervisor.subscribe())
    try:
        await supervisor.wait_until_subscribed(timeout=2)
        assert supervisor.raw_subscription is not original
        original._w3.provider.disconnect.assert_awaited_once()
        original._w3.subscription_manager.unsubscribe_all.assert_not_awaited()
        if checkpoint is None:
            replay.assert_not_awaited()
            assert chain_state.processed_block == 129
        else:
            replay.assert_awaited_once_with(
                checkpoint + 1, end_block=130, suppress_live_events_until=130
            )
        assert not supervisor._health.snapshot().catchup_active
    finally:
        supervisor.request_shutdown()
        await task


@pytest.mark.parametrize("failure", ["listener", "head", "replay"])
async def test_interrupted_startup_finishes_only_after_replacement_replays_from_disk(
    supervisor, chain_state, monkeypatch, failure
):
    await chain_state.checkpoint(123)
    first = supervisor.raw_subscription
    fetching = asyncio.Event()
    replaying = asyncio.Event()
    finish = asyncio.Event()

    async def lost_listener():
        await fetching.wait()
        raise RpcSubscriptionReconnectRequired.listener_stopped()

    async def get_head():
        # A live head arriving here cannot acknowledge any part of the missing history.
        await first._emit_subscription_block(Block(139))
        assert chain_state.processed_block == 123
        if failure == "listener":
            fetching.set()
            await asyncio.Event().wait()
        if failure == "head":
            raise RpcEndpointsUnavailable("cannot get head")
        return 140

    async def replay(start, *, end_block, suppress_live_events_until):
        if supervisor.raw_subscription is first:
            # Simulate a commit whose acknowledgement was interrupted.
            await ChainState(chain_state.database).checkpoint(125)
            raise RpcEndpointsUnavailable("backfill connection lost")
        assert start == (126 if failure == "replay" else 124)
        assert end_block == suppress_live_events_until == 130
        replaying.set()
        await finish.wait()
        await chain_state.checkpoint(130)

    first._w3.subscription_manager.handle_subscriptions.side_effect = lost_listener
    first.get_block_number = get_head
    monkeypatch.setattr(Subscription, "replay_blocks", AsyncMock(side_effect=replay))
    task = asyncio.create_task(supervisor.subscribe())
    ready = asyncio.create_task(supervisor.wait_until_subscribed())
    try:
        async with asyncio.timeout(2):
            await replaying.wait()
            assert not ready.done()
            assert supervisor._health.snapshot().catchup_active
            finish.set()
            await ready
        assert chain_state.processed_block == 130
        assert not supervisor._health.snapshot().catchup_active
    finally:
        ready.cancel()
        supervisor.request_shutdown()
        await task


@pytest.mark.parametrize("shutdown", [False, True])
async def test_daily_digest_waits_for_backfill_or_shutdown(supervisor, chain_state, shutdown):
    from sentinel.jobs import SCHEDULED_DIGESTS, JobContext

    await chain_state.checkpoint(123)
    await chain_state.complete_digest([], datetime(2026, 8, 7, 9, tzinfo=UTC))
    due = datetime(2026, 8, 8, 9, tzinfo=UTC)
    jobs = JobContext(config=supervisor.cfg, digest_names=SCHEDULED_DIGESTS, now=lambda: due)
    context = SimpleNamespace(
        runtime=SimpleNamespace(module_supervisor=supervisor, chain_state=chain_state)
    )
    name = DigestGroups.DEPOSITED_SIGNING_KEYS
    raw = supervisor.raw_subscription
    replaying = asyncio.Event()
    finish = asyncio.Event()

    async def replay(*args, **kwargs):
        replaying.set()
        await finish.wait()
        await chain_state.checkpoint(130)

    raw.replay_blocks = replay
    flush = AsyncMock(wraps=supervisor.flush_digest)
    supervisor.flush_digest = flush
    task = asyncio.create_task(supervisor.subscribe())
    try:
        async with asyncio.timeout(2):
            await replaying.wait()
            job = asyncio.create_task(jobs._flush_deposit_digest(context))
            await asyncio.sleep(0)
            assert not job.done()
            if shutdown:
                supervisor.request_shutdown()
                with pytest.raises(asyncio.CancelledError):
                    await job
                flush.assert_not_awaited()
                assert await chain_state.digest_due(name, due)
            else:
                finish.set()
                assert await job
                flush.assert_awaited_once_with(name, 130, due)
                assert not await chain_state.digest_due(name, due)
    finally:
        supervisor.request_shutdown()
        await task


@pytest.mark.parametrize(
    "checkpoint, block_from, expected_ranges, replayed",
    [
        (None, None, [(124, 130)], False),
        (120, 0, [(124, 130)], False),
        (120, None, [(121, 130)], True),
        (126, None, [(124, 126), (127, 130)], False),
    ],
)
async def test_operator_snapshot_gap_does_not_change_notification_replay(
    supervisor, chain_state, checkpoint, block_from, expected_ranges, replayed
):
    if checkpoint is not None:
        await chain_state.checkpoint(checkpoint)
    supervisor.cfg = supervisor.cfg.model_copy(update={"block_from": block_from})
    adapter = supervisor.module_runtime.module_adapter
    adapter.chain.w3 = SimpleNamespace(
        provider=SimpleNamespace(is_connected=AsyncMock(return_value=True)),
        eth=SimpleNamespace(get_block_number=AsyncMock(return_value=123)),
    )
    adapter.contracts.module.functions = Mock()
    count = AsyncMock(return_value=1)
    adapter.contracts.module.functions.getNodeOperatorsCount.return_value.call = count
    await adapter.warm_up()
    assert not adapter.is_valid_operator_id(1)
    raw = supervisor.raw_subscription
    added = replace(_make_event(125), event="NodeOperatorAdded", address=adapter.addresses.module)
    live = _make_event(131)
    consumer = SimpleNamespace(handle_events=AsyncMock())
    raw.add_event_consumer(consumer)
    ranges = []

    async def fetch(*, start_block, end_block):
        ranges.append((start_block, end_block))
        return [added] if start_block <= added.block <= end_block else []

    async def head():
        await raw._emit_subscription_event(live)
        return 130

    raw.get_block_number = head
    raw._event_log_reader = SimpleNamespace(
        connected_w3=AsyncMock(return_value=object()), fetch_events=fetch
    )
    task = asyncio.create_task(supervisor.subscribe())
    try:
        await supervisor.wait_until_subscribed(timeout=2)
        assert adapter.is_valid_operator_id(1)
        count.assert_awaited_once_with(block_identifier=123)
        assert ranges == expected_ranges
        delivered = [call.args[0] for call in consumer.handle_events.await_args_list]
        assert delivered == ([[added], [live]] if replayed else [[live]])
        supervisor._emit_notification.assert_not_awaited()
        assert chain_state.processed_block == (
            129 if checkpoint is None or block_from == 0 else 130
        )
    finally:
        supervisor.request_shutdown()
        await task


async def test_live_logs_during_head_read_are_reconciled_with_replay(supervisor, chain_state):
    await chain_state.checkpoint(123)
    raw = supervisor.raw_subscription
    consumer = SimpleNamespace(handle_events=AsyncMock())
    raw.add_event_consumer(consumer)
    replayed, live = _make_event(130), _make_event(131)

    async def head():
        await raw._emit_subscription_event(replayed)
        await raw._emit_subscription_event(live)
        await raw._emit_subscription_block(Block(131))
        assert chain_state.processed_block == 123
        return 130

    raw.get_block_number = head
    raw._event_log_reader = SimpleNamespace(
        connected_w3=AsyncMock(return_value=object()),
        fetch_events=AsyncMock(return_value=[replayed]),
    )
    task = asyncio.create_task(supervisor.subscribe())
    try:
        await supervisor.wait_until_subscribed(timeout=2)
        assert [call.args[0] for call in consumer.handle_events.await_args_list] == [
            [replayed],
            [live],
        ]
        assert chain_state.processed_block == 131
    finally:
        supervisor.request_shutdown()
        await task


@pytest.mark.asyncio
async def test_module_runtime_updates_state_before_notification_sink(chain_state):
    harness = _make_processing_harness(chain_state, aggregation_group=None, event_names=frozenset())
    calls = []
    harness.adapter.event_handlers["TestEvent"].update_state.side_effect = lambda adapter, event: (
        calls.append("state")
    )
    harness.sink.emit.side_effect = lambda event: calls.append("notification")

    await harness.processor.handle_events([_make_event(block=1)])

    assert calls == ["state", "notification"]


@pytest.mark.asyncio
async def test_module_runtime_queues_non_aggregated_event_notification(chain_state):
    harness = _make_processing_harness(chain_state, aggregation_group=None, event_names=frozenset())
    event = _make_event(block=1)

    await harness.processor.handle_events([event])

    harness.sink.emit.assert_awaited_once()
    emitted = harness.sink.emit.await_args.args[0]
    assert isinstance(emitted, EventNotification)
    assert emitted.source_events == (event,)


@pytest.mark.asyncio
async def test_module_runtime_buffers_deposit_until_digest_flush(chain_state, caplog):
    event = _make_signing_keys_event(
        event_name=DEPOSIT_EVENT,
        count=1,
        block=123,
        log_index=1,
    )
    harness = _make_processing_harness(chain_state, aggregation_group=None)
    with caplog.at_level("INFO"):
        await harness.processor.handle_events([event])
        notification_count = await harness.processor.flush_digest(
            DigestGroups.DEPOSITED_SIGNING_KEYS, event.block
        )

    processed = next(
        record for record in caplog.records if record.getMessage() == "Event processed"
    )
    assert processed.event_name == DEPOSIT_EVENT
    assert processed.block == event.block
    assert processed.log_index == event.log_index
    assert notification_count == 1
    harness.sink.emit.assert_awaited_once()


@pytest.mark.asyncio
async def test_subscription_catchup_suppresses_duplicate_live_events_only():
    try:
        subscription = _make_raw_subscription()
        consumer = SimpleNamespace(handle_events=AsyncMock())
        subscription.add_event_consumer(consumer)

        subscription._ignore_subscription_events_until_block = 100

        await subscription._emit_subscription_event(_make_event(block=99))
        consumer.handle_events.assert_not_awaited()

        await subscription._emit_events([_make_event(block=99)])
        consumer.handle_events.assert_awaited_once()

        subscription._ignore_subscription_events_until_block = 98
        await subscription._emit_subscription_event(_make_event(block=100))

        assert consumer.handle_events.await_count == 2
    finally:
        clear_config()


@pytest.mark.asyncio
async def test_replay_blocks_flushes_buffered_live_events_after_replayed_events():
    try:
        subscription = _make_raw_subscription()
        calls: list[tuple[str, int]] = []
        event_consumer = SimpleNamespace(
            handle_events=AsyncMock(
                side_effect=lambda events: calls.extend(("event", event.block) for event in events)
            )
        )
        block_consumer = SimpleNamespace(
            handle_block=AsyncMock(side_effect=lambda block: calls.append(("block", block.number)))
        )
        subscription.add_event_consumer(event_consumer)
        subscription.add_block_consumer(block_consumer)

        replayed_event = _make_event(block=100)
        live_event = _make_event(block=101)

        class FakeEventLogReader:
            async def connected_w3(self):
                return SimpleNamespace(
                    eth=SimpleNamespace(get_block_number=AsyncMock(return_value=100))
                )

            async def fetch_events(self, *, start_block: int, end_block: int):
                assert (start_block, end_block) == (100, 100)
                await subscription._emit_subscription_event(live_event)
                return [replayed_event]

        subscription._event_log_reader = FakeEventLogReader()

        await subscription.replay_blocks(100, 100, suppress_live_events_until=100)

        assert calls == [("event", 100), ("block", 100), ("event", 101)]
    finally:
        clear_config()


@pytest.mark.asyncio
async def test_replay_blocks_flushes_live_items_in_block_order():
    try:
        subscription = _make_raw_subscription()
        calls: list[tuple[str, int]] = []
        event_consumer = SimpleNamespace(
            handle_events=AsyncMock(
                side_effect=lambda events: calls.extend(("event", event.block) for event in events)
            )
        )
        block_consumer = SimpleNamespace(
            handle_block=AsyncMock(side_effect=lambda block: calls.append(("block", block.number)))
        )
        subscription.add_event_consumer(event_consumer)
        subscription.add_block_consumer(block_consumer)

        class FakeEventLogReader:
            async def connected_w3(self):
                return SimpleNamespace(
                    eth=SimpleNamespace(get_block_number=AsyncMock(return_value=100))
                )

            async def fetch_events(self, *, start_block: int, end_block: int):
                await subscription._emit_subscription_event(_make_event(block=102))
                await subscription._emit_subscription_block(Block(number=102))
                await subscription._emit_subscription_event(_make_event(block=101))
                await subscription._emit_subscription_block(Block(number=101))
                return []

        subscription._event_log_reader = FakeEventLogReader()

        await subscription.replay_blocks(100, 100, suppress_live_events_until=100)

        assert calls == [
            ("block", 100),
            ("event", 101),
            ("block", 101),
            ("event", 102),
            ("block", 102),
        ]
    finally:
        clear_config()


@pytest.mark.asyncio
async def test_replay_blocks_drains_event_received_during_buffer_flush():
    try:
        subscription = _make_raw_subscription()
        calls: list[tuple[str, int]] = []
        late_event = _make_event(block=102)

        async def handle_block(block):
            calls.append(("block", block.number))
            if block.number == 101:
                await subscription._emit_subscription_event(late_event)

        subscription.add_event_consumer(
            SimpleNamespace(
                handle_events=AsyncMock(
                    side_effect=lambda events: calls.extend(
                        ("event", event.block) for event in events
                    )
                )
            )
        )
        subscription.add_block_consumer(
            SimpleNamespace(handle_block=AsyncMock(side_effect=handle_block))
        )

        class FakeEventLogReader:
            async def connected_w3(self):
                return SimpleNamespace(
                    eth=SimpleNamespace(get_block_number=AsyncMock(return_value=100))
                )

            async def fetch_events(self, *, start_block: int, end_block: int):
                await subscription._emit_subscription_block(Block(number=101))
                return []

        subscription._event_log_reader = FakeEventLogReader()

        await subscription.replay_blocks(100, 100, suppress_live_events_until=100)

        assert calls == [("block", 100), ("block", 101), ("event", 102)]
    finally:
        clear_config()


@pytest.mark.asyncio
async def test_replay_blocks_keeps_suppressing_delayed_live_duplicates():
    try:
        subscription = _make_raw_subscription()
        consumer = SimpleNamespace(handle_events=AsyncMock())
        subscription.add_event_consumer(consumer)

        class FakeEventLogReader:
            async def connected_w3(self):
                return SimpleNamespace(
                    eth=SimpleNamespace(get_block_number=AsyncMock(return_value=100))
                )

            async def fetch_events(self, *, start_block: int, end_block: int):
                return []

        subscription._event_log_reader = FakeEventLogReader()

        await subscription.replay_blocks(100, 100, suppress_live_events_until=100)
        await subscription._emit_subscription_event(_make_event(block=100))
        await subscription._emit_subscription_event(_make_event(block=101))

        consumer.handle_events.assert_awaited_once()
        assert consumer.handle_events.await_args.args[0][0].block == 101
    finally:
        clear_config()


@pytest.mark.asyncio
async def test_replay_blocks_discards_buffered_live_events_when_replay_fails():
    try:
        subscription = _make_raw_subscription()
        consumer = SimpleNamespace(handle_events=AsyncMock())
        subscription.add_event_consumer(consumer)
        live_event = _make_event(block=101)

        class FakeEventLogReader:
            async def connected_w3(self):
                return SimpleNamespace(
                    eth=SimpleNamespace(get_block_number=AsyncMock(return_value=100))
                )

            async def fetch_events(self, *, start_block: int, end_block: int):
                assert (start_block, end_block) == (100, 100)
                await subscription._emit_subscription_event(live_event)
                raise RuntimeError("replay interrupted")

        subscription._event_log_reader = FakeEventLogReader()

        with pytest.raises(RuntimeError, match="replay interrupted"):
            await subscription.replay_blocks(100, 100, suppress_live_events_until=100)

        consumer.handle_events.assert_not_awaited()
    finally:
        clear_config()


@pytest.mark.asyncio
async def test_subscription_fans_out_events_and_blocks_to_all_consumers():
    try:
        subscription = _make_raw_subscription()
        event_consumer_1 = SimpleNamespace(handle_events=AsyncMock())
        event_consumer_2 = SimpleNamespace(handle_events=AsyncMock())
        block_consumer_1 = SimpleNamespace(handle_block=AsyncMock())
        block_consumer_2 = SimpleNamespace(handle_block=AsyncMock())
        subscription.add_event_consumer(event_consumer_1)
        subscription.add_event_consumer(event_consumer_2)
        subscription.add_block_consumer(block_consumer_1)
        subscription.add_block_consumer(block_consumer_2)
        event = _make_event(block=123)
        block = Block(number=123)

        await subscription._emit_events([event])
        await subscription._emit_block(block)

        event_consumer_1.handle_events.assert_awaited_once_with([event])
        event_consumer_2.handle_events.assert_awaited_once_with([event])
        block_consumer_1.handle_block.assert_awaited_once_with(block)
        block_consumer_2.handle_block.assert_awaited_once_with(block)
    finally:
        clear_config()


@pytest.mark.asyncio
async def test_new_head_marks_previous_block_as_complete():
    try:
        subscription = _make_raw_subscription()
        block_consumer = SimpleNamespace(handle_block=AsyncMock())
        subscription.add_block_consumer(block_consumer)

        await subscription._handle_new_head_subscription(SimpleNamespace(result={"number": "0x65"}))

        block_consumer.handle_block.assert_awaited_once_with(Block(number=100))
    finally:
        clear_config()


@pytest.mark.asyncio
async def test_live_log_removed_by_reorg_is_not_processed_as_new_event(monkeypatch):
    try:
        subscription = _make_raw_subscription()
        subscription._abi_by_topics = {"0xtopic": {"name": "TestEvent"}}  # noqa: SLF001
        event = _make_event(block=100)
        decode_event = Mock(return_value=event)
        monkeypatch.setattr("sentinel.rpc.decode_event", decode_event)
        event_consumer = SimpleNamespace(handle_events=AsyncMock())
        subscription.add_event_consumer(event_consumer)
        log = {"topics": ["0xtopic"], "blockNumber": "0x64", "removed": False}

        await subscription._handle_event_log_subscription(
            SimpleNamespace(result=log | {"removed": True})
        )

        decode_event.assert_not_called()
        event_consumer.handle_events.assert_not_awaited()

        await subscription._handle_event_log_subscription(SimpleNamespace(result=log))

        event_consumer.handle_events.assert_awaited_once_with([event])
    finally:
        clear_config()


def test_subscription_handlers_are_explicitly_sequential():
    try:
        subscription = _make_raw_subscription()
        subscription._event_sources = (  # noqa: SLF001
            EventSource(
                "module",
                "0x0000000000000000000000000000000000000001",
            ),
        )

        subscriptions = subscription._build_subscriptions()  # noqa: SLF001

        assert len(subscriptions) == 2
        assert all(item.parallelize is False for item in subscriptions)
    finally:
        clear_config()


@pytest.mark.asyncio
async def test_subscription_add_remove_consumers_updates_fanout_registry():
    try:
        subscription = _make_raw_subscription()
        consumer = SimpleNamespace(handle_events=AsyncMock())

        subscription.add_event_consumer(consumer)
        subscription.add_event_consumer(consumer)
        await subscription._emit_events([_make_event(block=1)])

        consumer.handle_events.assert_awaited_once()

        subscription.remove_event_consumer(consumer)
        subscription.remove_event_consumer(consumer)
        await subscription._emit_events([_make_event(block=2)])

        consumer.handle_events.assert_awaited_once()
    finally:
        clear_config()


@pytest.mark.asyncio
async def test_subscription_shutdown_suppresses_event_and_block_delivery():
    try:
        subscription = _make_raw_subscription()
        event_consumer = SimpleNamespace(handle_events=AsyncMock())
        block_consumer = SimpleNamespace(handle_block=AsyncMock())
        subscription.add_event_consumer(event_consumer)
        subscription.add_block_consumer(block_consumer)

        subscription.request_shutdown()
        await subscription._emit_subscription_event(_make_event(block=1))
        await subscription._emit_events([_make_event(block=2)])
        await subscription._emit_block(Block(number=2))

        event_consumer.handle_events.assert_not_awaited()
        block_consumer.handle_block.assert_not_awaited()
    finally:
        clear_config()


@pytest.mark.asyncio
async def test_subscription_stop_is_idempotent_for_concurrent_shutdowns():
    try:
        subscription = _make_raw_subscription()
        unsubscribe_all = AsyncMock()
        disconnect = AsyncMock()
        subscription._w3.subscription_manager = SimpleNamespace(  # noqa: SLF001
            unsubscribe_all=unsubscribe_all,
        )
        subscription._w3.provider = SimpleNamespace(disconnect=disconnect)  # noqa: SLF001

        await asyncio.gather(subscription.stop(), subscription.stop())

        unsubscribe_all.assert_awaited_once()
        disconnect.assert_awaited_once()
    finally:
        clear_config()


async def test_subscription_stop_finishes_when_disconnect_times_out(monkeypatch):
    try:
        subscription = _make_raw_subscription()
        unsubscribe_all = AsyncMock()
        disconnect = AsyncMock(side_effect=asyncio.Event().wait)
        subscription._w3.subscription_manager = SimpleNamespace(  # noqa: SLF001
            unsubscribe_all=unsubscribe_all,
        )
        subscription._w3.provider = SimpleNamespace(disconnect=disconnect)  # noqa: SLF001
        monkeypatch.setattr("sentinel.rpc.SUBSCRIPTION_STOP_TIMEOUT_SECONDS", 0)

        await asyncio.wait_for(subscription.stop(), timeout=1)

        unsubscribe_all.assert_awaited_once()
        disconnect.assert_awaited_once()
    finally:
        clear_config()


async def test_secret_rotation_finishes_with_unresponsive_subscription(
    chain_state, monkeypatch, tmp_path, fake_contract_addresses
):
    from sentinel.app.module_adapter import build_module_adapter_from_addresses
    from sentinel.app.secrets import SecretBundle
    from sentinel.jobs import SCHEDULED_DIGESTS, JobContext

    cfg = _make_config()
    w3 = _FakeRawW3()
    disconnect = AsyncMock()
    w3.provider = SimpleNamespace(is_connected=AsyncMock(return_value=True), disconnect=disconnect)
    unsubscribe_all = AsyncMock(side_effect=asyncio.Event().wait)
    w3.subscription_manager = SimpleNamespace(
        subscribe=AsyncMock(),
        handle_subscriptions=AsyncMock(side_effect=asyncio.Event().wait),
        unsubscribe_all=unsubscribe_all,
    )
    set_config(cfg)
    try:
        monkeypatch.setattr("sentinel.rpc.SUBSCRIPTION_STOP_TIMEOUT_SECONDS", 0)
        health = HealthState()
        chain = SharedChainConnection(w3)
        supervisor = ModuleRuntimeSupervisor(
            lambda: w3,
            config=cfg,
            health=health,
            module_adapter=build_module_adapter_from_addresses(
                fake_contract_addresses(), w3, cfg.module_ui_url, chain
            ),
            state=chain_state,
            emit_notification=AsyncMock(),
        )
        secrets = tmp_path / "secrets.env"
        secrets.write_text("SECRET_VERSION=2\n")
        jobs = JobContext(
            config=cfg, digest_names=SCHEDULED_DIGESTS, secret_bundle=SecretBundle(secrets, 1)
        )
        context = SimpleNamespace(job=None, runtime=SimpleNamespace(module_supervisor=supervisor))
        supervisor.raw_subscription.get_block_number = AsyncMock(return_value=123)
        subscription_task = asyncio.create_task(supervisor.subscribe())
        try:
            async with asyncio.timeout(1):
                await supervisor.wait_until_subscribed()
                assert await jobs._check_secret_rotation(context) is True
                await subscription_task
        finally:
            if not subscription_task.done():
                subscription_task.cancel()
                await asyncio.gather(subscription_task, return_exceptions=True)

        unsubscribe_all.assert_awaited_once()
        disconnect.assert_awaited_once()
        assert not health.snapshot().subscription_active
    finally:
        clear_config()


@pytest.mark.asyncio
async def test_subscription_stop_does_not_hide_unexpected_value_error():
    try:
        subscription = _make_raw_subscription()
        unsubscribe_all = AsyncMock(side_effect=ValueError("list.remove(x): x not in list"))
        disconnect = AsyncMock()
        subscription._w3.subscription_manager = SimpleNamespace(  # noqa: SLF001
            unsubscribe_all=unsubscribe_all,
        )
        subscription._w3.provider = SimpleNamespace(disconnect=disconnect)  # noqa: SLF001

        with pytest.raises(ValueError, match="list.remove"):
            await subscription.stop()

        unsubscribe_all.assert_awaited_once()
        disconnect.assert_awaited_once()
    finally:
        clear_config()


@pytest.mark.asyncio
async def test_subscription_abort_does_not_unsubscribe_stale_ids():
    try:
        subscription = _make_raw_subscription()
        unsubscribe_all = AsyncMock()
        disconnect = AsyncMock()
        subscription._w3.subscription_manager = SimpleNamespace(  # noqa: SLF001
            unsubscribe_all=unsubscribe_all,
        )
        subscription._w3.provider = SimpleNamespace(disconnect=disconnect)  # noqa: SLF001

        await subscription.abort()

        unsubscribe_all.assert_not_awaited()
        disconnect.assert_awaited_once()
    finally:
        clear_config()


@pytest.mark.asyncio
async def test_total_signing_key_count_events_are_aggregated_once_per_block(chain_state):
    block_events = [
        _make_signing_keys_event(count=1, log_index=1),
        _make_signing_keys_event(count=3, tx="0xfeedbeef", log_index=3),
        _make_signing_keys_event(
            node_operator_id=2,
            count=4,
            log_index=4,
        ),
    ]
    harness = _make_processing_harness(
        chain_state,
        aggregation_group=AggregationGroups.TOTAL_SIGNING_KEY_COUNTS,
    )

    for event in block_events:
        await harness.processor.handle_events([event])
    await harness.processor.handle_block(Block(number=123))

    prepared = [call.args[0] for call in harness.sink.emit.await_args_list]
    assert len(prepared) == 2
    assert all(isinstance(event, EventNotification) for event in prepared)
    prepared_by_key = {(event.event, event.args["nodeOperatorId"]): event for event in prepared}
    assert prepared_by_key[("TotalSigningKeysCountChanged", 1)].args == {
        "nodeOperatorId": 1,
        "totalKeysCount": 3,
    }
    assert prepared_by_key[("TotalSigningKeysCountChanged", 1)].source_events == (
        block_events[0],
        block_events[1],
    )
    assert prepared_by_key[("TotalSigningKeysCountChanged", 2)].args == {
        "nodeOperatorId": 2,
        "totalKeysCount": 4,
    }
    assert chain_state.processed_block == 123


@pytest.mark.asyncio
async def test_distribution_report_events_are_aggregated_in_one_block_window(chain_state):
    sink = SimpleNamespace(emit=AsyncMock())
    aggregation = EventProcessor(
        state=chain_state,
        module_adapter=SimpleNamespace(
            event_handlers={
                "DistributionLogUpdated": EventHandler(
                    "DistributionLogUpdated", notification=AsyncMock()
                )
            },
            event_aggregators=lambda: (DistributionReportAggregator(),),
        ),
        emit_notification=sink.emit,
    )
    first_report = (
        _make_distribution_event(
            "ModuleFeeDistributed",
            transaction_index=4,
            log_index=10,
            distributed=0,
        ),
        _make_distribution_event(
            "DistributionLogUpdated",
            transaction_index=4,
            log_index=11,
        ),
    )
    for event in reversed(first_report):
        await aggregation.handle_events([event])

    assert chain_state.pending_windows == 1
    ((window, _),) = await chain_state.ready_windows(123)
    assert window.aggregation_key == AggregationKey.global_key()
    sink.emit.assert_not_awaited()

    await aggregation.handle_block(Block(123))

    notification = sink.emit.await_args.args[0]
    assert notification.source_events == first_report
    assert notification.event == "DistributionLogUpdated"
    assert chain_state.pending_windows == 0


def test_distribution_report_aggregator_warns_about_incomplete_pair(caplog):
    event = _make_distribution_event(
        "ModuleFeeDistributed",
        transaction_index=4,
        log_index=10,
    )

    with caplog.at_level("WARNING"):
        notifications = DistributionReportAggregator().aggregate((event,))

    assert notifications == []
    assert "Incomplete distribution report aggregation" in caplog.text
    assert caplog.records[-1].missing_event_names == ["DistributionLogUpdated"]


def test_distribution_report_aggregator_warns_about_cross_transaction_pair(caplog):
    events = (
        _make_distribution_event(
            "ModuleFeeDistributed",
            transaction_index=4,
            log_index=10,
        ),
        _make_distribution_event(
            "DistributionLogUpdated",
            transaction_index=7,
            log_index=11,
        ),
    )

    with caplog.at_level("WARNING"):
        notifications = DistributionReportAggregator().aggregate(events)

    assert notifications == []
    assert "Distribution report events span multiple transactions" in caplog.text


@pytest.mark.asyncio
async def test_deposit_digest_flushes_completed_events_and_keeps_newer_events(chain_state):
    first_event = _make_signing_keys_event(
        event_name=DEPOSIT_EVENT,
        count=1,
        block=123,
        log_index=1,
    )
    last_ready_event = _make_signing_keys_event(
        event_name=DEPOSIT_EVENT,
        count=2,
        block=125,
        tx="0xfeedbeef",
        log_index=2,
    )
    other_operator_event = _make_signing_keys_event(
        event_name=DEPOSIT_EVENT,
        node_operator_id=2,
        count=4,
        block=124,
        tx="0xcafebabe",
        log_index=3,
    )
    newer_event = _make_signing_keys_event(
        event_name=DEPOSIT_EVENT,
        count=3,
        block=126,
        tx="0xfacefeed",
        log_index=4,
    )
    harness = _make_processing_harness(chain_state, aggregation_group=None)

    for event in (first_event, other_operator_event, last_ready_event, newer_event):
        await harness.processor.handle_events([event])
    notification_count = await harness.processor.flush_digest(
        DigestGroups.DEPOSITED_SIGNING_KEYS, last_ready_event.block
    )

    assert notification_count == 1
    prepared = [call.args[0] for call in harness.sink.emit.await_args_list]
    assert len(prepared) == 1
    assert prepared[0].event == DEPOSIT_EVENT
    assert prepared[0].args == {"nodeOperatorId": 1, "depositedKeysCount": 2}
    assert prepared[0].source_events == (
        first_event,
        other_operator_event,
        last_ready_event,
    )
    assert (await chain_state.digest(DigestGroups.DEPOSITED_SIGNING_KEYS, 999))[0] == (newer_event,)


@pytest.mark.asyncio
async def test_deposit_digest_keeps_events_when_emit_fails(chain_state):
    event = _make_signing_keys_event(
        event_name=DEPOSIT_EVENT,
        count=1,
        block=123,
        log_index=1,
    )
    harness = _make_processing_harness(chain_state, aggregation_group=None)
    await harness.processor.handle_events([event])
    harness.sink.emit.side_effect = RuntimeError("queue unavailable")

    with pytest.raises(RuntimeError, match="queue unavailable"):
        await harness.processor.flush_digest(DigestGroups.DEPOSITED_SIGNING_KEYS, event.block)

    assert (await chain_state.digest(DigestGroups.DEPOSITED_SIGNING_KEYS, 999))[0] == (event,)


@pytest.mark.asyncio
async def test_deposit_digest_does_not_discard_event_added_during_emit(chain_state):
    ready_event = _make_signing_keys_event(
        event_name=DEPOSIT_EVENT,
        count=1,
        block=123,
        log_index=1,
    )
    newer_event = _make_signing_keys_event(
        event_name=DEPOSIT_EVENT,
        count=2,
        block=124,
        tx="0xfeedbeef",
        log_index=2,
    )
    harness = _make_processing_harness(chain_state, aggregation_group=None)
    replacement = _make_processing_harness(chain_state).processor

    async def append_from_replacement_runtime(_notification: EventNotification) -> None:
        await replacement.handle_events([newer_event])

    await harness.processor.handle_events([ready_event])
    harness.sink.emit.side_effect = append_from_replacement_runtime

    await harness.processor.flush_digest(DigestGroups.DEPOSITED_SIGNING_KEYS, ready_event.block)

    assert (await chain_state.digest(DigestGroups.DEPOSITED_SIGNING_KEYS, 999))[0] == (newer_event,)


@pytest.mark.asyncio
async def test_named_digests_keep_and_flush_events_independently(chain_state):
    other_digest_name = "operator_updates"
    deposit_event = _make_signing_keys_event(
        event_name=DEPOSIT_EVENT,
        count=1,
        block=123,
        log_index=1,
    )
    other_event = _make_signing_keys_event(
        event_name=TOTAL_SIGNING_KEYS_COUNT_CHANGED,
        count=2,
        block=124,
        tx="0xfeedbeef",
        log_index=2,
    )
    harness = _make_processing_harness(chain_state, aggregation_group=None)
    harness.adapter.event_handlers[TOTAL_SIGNING_KEYS_COUNT_CHANGED] = EventHandler(
        TOTAL_SIGNING_KEYS_COUNT_CHANGED, notification=AsyncMock(), digest_name=other_digest_name
    )
    await harness.processor.handle_events([deposit_event])
    await harness.processor.handle_events([other_event])
    await harness.processor.flush_digest(DigestGroups.DEPOSITED_SIGNING_KEYS, other_event.block)

    assert (await chain_state.digest(DigestGroups.DEPOSITED_SIGNING_KEYS, 999))[0] == ()
    assert (await chain_state.digest(other_digest_name, 999))[0] == (other_event,)


def test_registration_rejects_multiple_event_types_for_one_digest():
    register = RegisterEventHandler({})
    register(DEPOSIT_EVENT, digest_name="shared_digest")(AsyncMock())
    with pytest.raises(ValueError, match="assigned to multiple events"):
        register(TOTAL_SIGNING_KEYS_COUNT_CHANGED, digest_name="shared_digest")(AsyncMock())


def test_registration_rejects_replacing_an_existing_state_update():
    register = RegisterEventHandler({})
    register.state_only("Added", AsyncMock())
    with pytest.raises(ValueError, match="Duplicate event registration: Added"):
        register("Added")(AsyncMock())


def test_only_notifications_need_templates_even_when_disabled():
    register = RegisterEventHandler({})
    register.state_only("Added", AsyncMock())
    register("Changed", notification_disabled=True)(AsyncMock())
    register.validate({"Changed": str}, {"Changed": "Name changed"})
    with pytest.raises(ValueError, match="messages mismatch.*Added"):
        register.validate({"Changed": str, "Added": str}, {"Changed": "Name changed"})
    with pytest.raises(ValueError, match="descriptions mismatch.*Changed"):
        register.validate({"Changed": str}, {})


def test_event_handler_rejects_empty_or_buffered_state_only_registrations():
    with pytest.raises(ValueError, match="has no handler"):
        EventHandler("Empty")
    with pytest.raises(ValueError, match="cannot be buffered"):
        EventHandler("Added", update_state=AsyncMock(), digest_name="daily")
    with pytest.raises(ValueError, match="cannot be buffered"):
        EventHandler("Added", update_state=AsyncMock(), aggregation_group=AggregationGroup("keys"))


def test_event_handler_rejects_aggregation_and_digest_buffering_together():
    with pytest.raises(ValueError, match="cannot use both aggregation and digest buffering"):
        EventHandler(
            event=DEPOSIT_EVENT,
            notification=AsyncMock(),
            aggregation_group=AggregationGroups.TOTAL_SIGNING_KEY_COUNTS,
            digest_name=DigestGroups.DEPOSITED_SIGNING_KEYS,
        )


def test_global_event_aggregator_batches_all_operators_in_one_block():
    aggregator = GlobalEventAggregator(
        group=AggregationGroups.NODE_OPERATOR_EFFECTIVE_WEIGHT_CHANGES,
        event_names=frozenset({"NodeOperatorEffectiveWeightChanged"}),
    )
    events = [
        Event(
            event="NodeOperatorEffectiveWeightChanged",
            args={"nodeOperatorId": node_operator_id, "oldWeight": 1, "newWeight": 2},
            block=123,
            tx=HexBytes(node_operator_id),
            address="0x0000000000000000000000000000000000000000",
            log_index=node_operator_id,
            transaction_index=0,
        )
        for node_operator_id in (10, 11)
    ]

    notifications = aggregator.aggregate(reversed(events))

    assert len(notifications) == 1
    assert notifications[0].source_events == tuple(events)


def test_operator_group_aggregator_only_accepts_group_state_events():
    aggregator = OperatorGroupChangeAggregator()
    events = [
        _make_operator_group_event(
            "NodeOperatorEffectiveWeightChanged",
            log_index=1,
            group_info=None,
        ),
        _make_operator_group_event(
            "BondCurveWeightSet",
            log_index=2,
            group_info=None,
        ),
    ]

    assert aggregator.event_names == {
        "OperatorGroupCreated",
        "OperatorGroupUpdated",
        "OperatorGroupCleared",
    }
    assert aggregator.aggregate(events) == []


def test_operator_group_aggregator_collapses_clear_and_create_into_update_diff():
    recreated_group = {
        "name": "New Group",
        "subNodeOperators": [
            {"nodeOperatorId": 10, "share": 10_000},
        ],
    }
    events = [
        _make_operator_group_event("OperatorGroupCleared", group_id=7, log_index=1),
        _make_operator_group_event(
            "OperatorGroupCreated",
            group_id=7,
            group_info=recreated_group,
            log_index=3,
        ),
    ]

    notifications = OperatorGroupChangeAggregator().aggregate(events)

    assert len(notifications) == 1
    assert notifications[0].event == "OperatorGroupUpdated"
    assert notifications[0].args == {
        "groupId": 7,
        "groupInfo": recreated_group,
    }


def test_operator_group_aggregator_collapses_intermediate_and_final_updates():
    intermediate_event = _make_operator_group_event(
        "OperatorGroupUpdated",
        group_id=7,
        group_info={"name": "Group", "subNodeOperators": []},
        log_index=1,
    )
    final_group = {
        "name": "Group",
        "subNodeOperators": [{"nodeOperatorId": 10, "share": 10_000}],
    }
    final_event = _make_operator_group_event(
        "OperatorGroupUpdated",
        group_id=7,
        group_info=final_group,
        log_index=2,
    )

    notifications = OperatorGroupChangeAggregator().aggregate([intermediate_event, final_event])

    assert len(notifications) == 1
    assert notifications[0].source_events == (intermediate_event, final_event)
    assert notifications[0].args == {"groupId": 7, "groupInfo": final_group}


@pytest.mark.asyncio
async def test_aggregation_window_remains_pending_when_emit_fails(chain_state):
    block_events = [
        _make_signing_keys_event(count=1, log_index=1),
        _make_signing_keys_event(count=2, log_index=2),
    ]
    harness = _make_processing_harness(
        chain_state,
        aggregation_group=AggregationGroups.TOTAL_SIGNING_KEY_COUNTS,
    )
    harness.sink.emit.side_effect = RuntimeError("queue unavailable")

    for event in block_events:
        await harness.processor.handle_events([event])
    with pytest.raises(RuntimeError, match="queue unavailable"):
        await harness.processor.handle_block(Block(number=123))

    event_names = frozenset({TOTAL_SIGNING_KEYS_COUNT_CHANGED})
    window = NodeOperatorEventAggregator(
        group=AggregationGroups.TOTAL_SIGNING_KEY_COUNTS,
        event_names=event_names,
    ).window_for(block_events[0])
    window = replace(window, events=tuple(block_events))
    assert [w for w, _ in await chain_state.ready_windows(123)] == [window]


@pytest.mark.asyncio
async def test_explicit_replay_emits_completed_aggregation_again(chain_state):
    event = _make_signing_keys_event(count=1, log_index=1)
    harness = _make_processing_harness(
        chain_state,
        aggregation_group=AggregationGroups.TOTAL_SIGNING_KEY_COUNTS,
    )

    await harness.processor.handle_events([event])
    await harness.processor.handle_block(Block(event.block))
    await harness.processor.handle_events([event])
    await harness.processor.handle_block(Block(event.block))

    assert harness.sink.emit.await_count == 2


@pytest.mark.asyncio
async def test_explicit_replay_closes_multi_block_window_on_replayed_block(chain_state):
    aggregation_group = AggregationGroup(name="replayed_group", window_blocks=3)
    first_event = _make_signing_keys_event(count=1, block=100, log_index=1)
    last_event = _make_signing_keys_event(count=2, block=102, log_index=2)
    await chain_state.checkpoint(500)
    harness = _make_processing_harness(
        chain_state,
        aggregation_group=aggregation_group,
    )

    await harness.processor.handle_events([first_event])
    await harness.processor.handle_events([last_event])

    harness.sink.emit.assert_not_awaited()
    await harness.processor.handle_block(Block(102))

    harness.sink.emit.assert_awaited_once()
    emitted = harness.sink.emit.await_args.args[0]
    assert emitted.source_events == (first_event, last_event)


@pytest.mark.asyncio
async def test_multi_block_aggregation_window_schedules_lazy_flush(chain_state):
    aggregation_group = AggregationGroup(
        name="total_signing_key_counts",
        window_blocks=3,
    )
    aggregator = NodeOperatorEventAggregator(
        group=aggregation_group,
        event_names=frozenset({TOTAL_SIGNING_KEYS_COUNT_CHANGED}),
    )
    event = _make_signing_keys_event(count=1, block=100, log_index=1)
    later_event = _make_signing_keys_event(count=2, block=101, log_index=2)
    harness = _make_processing_harness(
        chain_state,
        aggregation_group=aggregation_group,
        event_names=frozenset({TOTAL_SIGNING_KEYS_COUNT_CHANGED}),
    )

    await harness.processor.handle_events([event])
    await harness.processor.handle_events([later_event])

    harness.sink.emit.assert_not_awaited()
    assert [w for w, _ in await chain_state.ready_windows(102)] == [
        replace(aggregator.window_for(event), events=(event, later_event))
    ]
    await harness.processor.handle_block(Block(102))
    harness.sink.emit.assert_awaited_once()


@pytest.mark.asyncio
async def test_aggregation_window_deduplicates_replayed_event(chain_state):
    event = _make_signing_keys_event(count=1, block=100, log_index=1)
    harness = _make_processing_harness(
        chain_state,
        aggregation_group=AggregationGroups.TOTAL_SIGNING_KEY_COUNTS,
    )

    await harness.processor.handle_events([event])
    await harness.processor.handle_events([event])
    await harness.processor.handle_block(Block(100))

    emitted = harness.sink.emit.await_args.args[0]
    assert emitted.source_events == (event,)


@pytest.mark.asyncio
async def test_pending_aggregation_window_resumes_from_persisted_state(chain_state):
    aggregation_group = AggregationGroup(
        name="total_signing_key_counts",
        window_blocks=3,
    )
    aggregator = NodeOperatorEventAggregator(
        group=aggregation_group,
        event_names=frozenset({TOTAL_SIGNING_KEYS_COUNT_CHANGED}),
    )
    first_event = _make_signing_keys_event(count=1, block=100, log_index=1)
    second_event = _make_signing_keys_event(count=2, block=102, log_index=2)
    for event in (first_event, second_event):
        await chain_state.append(
            [BufferedEvent(event, aggregator.group.name, aggregator.window_for(event))]
        )
    await chain_state.checkpoint(102)
    await chain_state.database.close()
    await chain_state.database.open(123)
    chain_state = ChainState(chain_state.database)
    await chain_state.load()
    harness = _make_processing_harness(
        chain_state,
        aggregation_group=aggregation_group,
        event_names=aggregator.event_names,
    )

    await harness.processor.resume_pending()

    assert chain_state.pending_windows == 0
    harness.sink.emit.assert_awaited_once()
    emitted = harness.sink.emit.await_args.args[0]
    assert isinstance(emitted, EventNotification)
    assert emitted.source_events == (first_event, second_event)


@pytest.mark.asyncio
async def test_unknown_persisted_aggregation_window_is_discarded(chain_state, caplog):
    window = AggregationWindow(
        group="removed_group",
        aggregation_key=AggregationKey.global_key(),
        start_block=100,
        end_block=100,
    )
    harness = _make_processing_harness(
        chain_state,
        aggregation_group=None,
        event_names=frozenset(),
    )
    await chain_state.append([BufferedEvent(_make_event(block=100), window.group, window)])

    with caplog.at_level("WARNING"):
        await harness.processor.handle_block(Block(100))

    assert chain_state.pending_windows == 0
    assert "Discarding aggregation window without registered aggregator" in caplog.text
    harness.sink.emit.assert_not_awaited()


@pytest.mark.asyncio
async def test_pending_aggregation_is_emitted_once_on_restart(chain_state):
    group = AggregationGroup(name="total_signing_key_counts", window_blocks=3)
    harness = _make_processing_harness(chain_state, aggregation_group=group)
    events = [
        _make_signing_keys_event(count=1, block=100, log_index=1),
        _make_signing_keys_event(count=2, block=102, log_index=2),
    ]
    await harness.processor.handle_events(events)
    await chain_state.checkpoint(102)
    await chain_state.database.close()
    await chain_state.database.open(123)
    restored = ChainState(chain_state.database)
    await restored.load()
    assert restored.pending_windows == 1
    application = SimpleNamespace(update_queue=SimpleNamespace(put=AsyncMock()))
    processor = EventProcessor(
        state=restored,
        module_adapter=harness.adapter,
        emit_notification=TelegramNotificationSink(application).emit,
    )
    await processor.resume_pending()
    await processor.resume_pending()
    assert restored.pending_windows == 0
    application.update_queue.put.assert_awaited_once_with(EventNotification(tuple(events)))


@pytest.mark.asyncio
async def test_process_event_log_does_not_advance_persisted_block(chain_state):
    await chain_state.checkpoint(100)
    harness = _make_processing_harness(chain_state, aggregation_group=None, event_names=frozenset())

    await harness.processor.handle_events([_make_event(block=200)])

    assert chain_state.processed_block == 100


@pytest.mark.asyncio
async def test_handle_event_log_does_not_advance_persisted_block(chain_state):
    sub = _make_notification_handler(event_messages_return=None)
    context = await _make_context(chain_state, block=100)

    await sub.handle_event_log(EventNotification.from_event(_make_event(block=200)), context)

    assert chain_state.processed_block == 100


@pytest.mark.asyncio
async def test_notification_log_is_emitted_only_with_sent_messages(chain_state, caplog):
    sub = _make_notification_handler(event_messages_return=None)
    context = await _make_context(chain_state, block=100)

    with caplog.at_level("INFO", logger="sentinel.app.telegram_adapters"):
        await sub.handle_event_log(EventNotification.from_event(_make_event(block=200)), context)

    assert not any(
        record.getMessage().startswith("Notification handled on the block")
        for record in caplog.records
    )
    assert not any(record.getMessage().startswith("Messages sent:") for record in caplog.records)


@pytest.mark.asyncio
async def test_notification_log_includes_messages_sent_count(chain_state, caplog):
    plan = NotificationPlan.broadcast("Test notification")
    sub = _make_notification_handler(event_messages_return=plan)
    context = await _make_context(chain_state, 100)
    await Subscriptions(chain_state.database).membership(100, "private", True)

    with caplog.at_level("INFO", logger="sentinel.app.telegram_adapters"):
        await sub.handle_event_log(EventNotification.from_event(_make_event(block=200)), context)

    handled = next(
        record
        for record in caplog.records
        if record.getMessage().startswith("Notification handled on the block")
    )
    assert "Messages sent: 1" in handled.getMessage()
    assert handled.event_name == "TestEvent"
    assert handled.block == 200
    assert handled.source_event_count == 1
    assert handled.sent_messages == 1
    context.bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_per_chat_notification_sends_one_filtered_digest_per_chat(chain_state):
    plan = NotificationPlan.per_chat(
        node_operator_ids={"1", "2"},
        render=lambda node_operator_ids: (",".join(sorted(node_operator_ids)),),
    )
    sub = _make_notification_handler(event_messages_return=plan)
    context = await _make_context(chain_state, 100)
    for chat, ops in [(100, ["1"]), (200, ["2"]), (300, ["1", "2"])]:
        await Subscriptions(chain_state.database).follow(chat, "private", ops)

    await sub.handle_event_log(EventNotification.from_event(_make_event(block=200)), context)

    messages_by_chat = {
        call.kwargs["chat_id"]: call.kwargs["text"]
        for call in context.bot.send_message.await_args_list
    }
    assert messages_by_chat == {
        100: "1",
        200: "2",
        300: "1,2",
    }


@pytest.mark.asyncio
async def test_per_chat_renderer_selects_specific_message_or_fallback(chain_state):
    plan = NotificationPlan.per_chat(
        {"1", "2"},
        lambda node_operator_ids: ("specific",) if "1" in node_operator_ids else ("fallback",),
    )
    sub = _make_notification_handler(event_messages_return=plan)
    context = await _make_context(chain_state, 100)
    for chat, ops in [(100, ["1"]), (200, ["2"]), (300, ["1", "2"])]:
        await Subscriptions(chain_state.database).follow(chat, "private", ops)

    await sub.handle_event_log(EventNotification.from_event(_make_event(block=200)), context)

    messages_by_chat: dict[int, list[str]] = {}
    for call in context.bot.send_message.await_args_list:
        messages_by_chat.setdefault(call.kwargs["chat_id"], []).append(call.kwargs["text"])
    assert messages_by_chat == {
        100: ["specific"],
        200: ["fallback"],
        300: ["specific"],
    }


@pytest.mark.asyncio
async def test_handle_event_log_does_not_regress_persisted_block(chain_state):
    sub = _make_notification_handler(event_messages_return=None)
    context = await _make_context(chain_state, block=500)

    await sub.handle_event_log(EventNotification.from_event(_make_event(block=300)), context)

    assert chain_state.processed_block == 500


@pytest.mark.asyncio
async def test_handle_event_log_does_not_advance_block_with_notification_plan(chain_state):
    plan = NotificationPlan.broadcast("Test notification")
    sub = _make_notification_handler(event_messages_return=plan)
    context = await _make_context(chain_state, block=100)

    await sub.handle_event_log(EventNotification.from_event(_make_event(block=200)), context)

    assert chain_state.processed_block == 100


@pytest.mark.asyncio
async def test_broadcast_reaches_active_chats_without_subscriptions(chain_state):
    plan = NotificationPlan.broadcast("Module update")
    sub = _make_notification_handler(event_messages_return=plan)
    context = await _make_context(chain_state, 100)
    for chat, kind in [(100, "private"), (200, "group"), (300, "channel")]:
        await Subscriptions(chain_state.database).membership(chat, kind, True)

    await sub.handle_event_log(EventNotification.from_event(_make_event(block=200)), context)

    assert {call.kwargs["chat_id"] for call in context.bot.send_message.await_args_list} == {
        100,
        200,
        300,
    }


@pytest.mark.asyncio
async def test_process_new_block_advances_persisted_block(chain_state):
    await chain_state.checkpoint(100)
    harness = _make_processing_harness(chain_state, aggregation_group=None, event_names=frozenset())

    await harness.processor.handle_block(Block(number=200))

    assert chain_state.processed_block == 200


@pytest.mark.asyncio
async def test_process_new_block_does_not_regress_persisted_block(chain_state):
    await chain_state.checkpoint(500)
    harness = _make_processing_harness(chain_state, aggregation_group=None, event_names=frozenset())

    await harness.processor.handle_block(Block(number=300))

    assert chain_state.processed_block == 500


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("head", "expected_checkpoint"),
    [(0, 0), (1, 0), (25_586_956, 25_586_955)],
)
async def test_initial_subscription_persists_pre_head_boundary(
    supervisor, chain_state, head: int, expected_checkpoint: int
):
    raw = supervisor.raw_subscription
    raw.get_block_number = AsyncMock(return_value=head)
    raw.replay_blocks = AsyncMock()
    task = asyncio.create_task(supervisor.subscribe())
    try:
        await supervisor.wait_until_subscribed(timeout=2)
        state = ChainState(chain_state.database)
        await state.load()
        assert state.processed_block == expected_checkpoint
        raw.replay_blocks.assert_not_awaited()
    finally:
        supervisor.request_shutdown()
        await task


async def test_backfill_checkpoints_only_after_last_batch_and_replays_idempotently(chain_state):
    from sqlalchemy import text
    from sqlalchemy.exc import IntegrityError

    await chain_state.checkpoint(9)
    subscription = _make_raw_subscription()
    harness = _make_processing_harness(
        chain_state, aggregation_group=AggregationGroups.VALIDATOR_WITHDRAWALS
    )
    subscription.add_event_consumer(harness.processor)
    subscription.add_block_consumer(harness.processor)
    events = [
        _make_signing_keys_event(block=10 + i // REPLAY_EVENT_BATCH, log_index=i, count=1)
        for i in range(REPLAY_EVENT_BATCH + 3)
    ]
    subscription._event_log_reader = SimpleNamespace(
        connected_w3=AsyncMock(return_value=object()), fetch_events=AsyncMock(return_value=events)
    )
    try:
        # Interrupt the second write, after a durable prefix. No cursor may skip the suffix.
        async with chain_state.database.transaction() as session:
            await session.execute(
                text(f"""CREATE TRIGGER fail_log BEFORE INSERT ON pending_events
                WHEN NEW.log_index={REPLAY_EVENT_BATCH + 1} BEGIN SELECT RAISE(ABORT,'aborted'); END""")
            )
        with pytest.raises(IntegrityError):
            await subscription.replay_blocks(10, 11)
        await chain_state.database.close()
        await chain_state.database.open(123)
        await chain_state.load()
        assert (chain_state.processed_block, chain_state.pending_windows) == (9, 1)
        assert len((await chain_state.ready_windows(14))[0][0].events) == REPLAY_EVENT_BATCH
        async with chain_state.database.transaction() as session:
            await session.execute(text("DROP TRIGGER fail_log"))
        await subscription.replay_blocks(10, 11)
        assert (chain_state.processed_block, chain_state.pending_windows) == (11, 1)
        harness.sink.emit.assert_not_awaited()
        subscription._event_log_reader.fetch_events.return_value = []
        await subscription.replay_blocks(12, 14)
        assert (chain_state.processed_block, chain_state.pending_windows) == (14, 0)
        harness.sink.emit.assert_awaited_once()
        assert harness.sink.emit.await_args.args[0].source_events == tuple(events)
    finally:
        clear_config()
