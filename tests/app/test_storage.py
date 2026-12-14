import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from hexbytes import HexBytes
from sentinel.app.chain_state import BufferedEvent, ChainState
from sentinel.app.chats import Subscriptions
from sentinel.app.database_models import ChatRow
from sentinel.app.telegram_adapters import send_to_chats
from sentinel.models import Block, Event, EventHandler
from sentinel.modules.aggregation import AggregationGroups, NodeOperatorEventAggregator
from sentinel.services.aggregation import EventProcessor
from sentinel.services.digest import DigestGroups
from sqlalchemy import event as sql_event
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from telegram.error import ChatMigrated
from web3.datastructures import AttributeDict


async def test_distinct_routes_and_breakdown_exclude_inactive_and_unsubscribed_chats(subscriptions):
    await subscriptions.follow(1, "private", ["010"])
    await subscriptions.follow(2, "supergroup", ["10", "20"])
    await subscriptions.membership(3, "private", True)
    await subscriptions.follow(4, "channel", ["20"])
    await subscriptions.membership(4, "channel", False)
    assert await subscriptions.targets() == {1, 2}
    assert await subscriptions.targets(["10", "20"]) == {1, 2}
    assert await subscriptions.by_operator(["010", "20", "30"]) == {"10": {1, 2}, "20": {2}}
    assert await subscriptions.targets([]) == set()
    assert await subscriptions.targets(["020"]) == {2}
    assert await subscriptions.counts() == (
        2,
        {
            "10": {"private": 1, "group": 1, "channel": 0, "total": 2},
            "20": {"private": 0, "group": 1, "channel": 0, "total": 1},
        },
    )


async def test_batch_is_atomic_and_immediately_visible_to_another_connection(
    database, database_factory, subscriptions
):
    reader = Subscriptions(await database_factory())
    huge = str(2**256 - 1)
    await subscriptions.follow(1, "private", ["０", "0", "00", "٠٢", "2", huge])
    assert await reader.following(1) == {"0", "2", huge}
    assert await reader.unfollow(1, ["02", "3", "nondecimal"]) == ["3", "nondecimal"]
    assert await subscriptions.following(1) == {"0", "2", huge}
    assert await subscriptions.unfollow(1, ["02", "2", huge]) == []
    await database.close()
    await database.open(123)
    assert await subscriptions.following(1) == {"0"}
    assert await subscriptions.targets([huge]) == set()


async def test_subscription_batch_failure_rolls_back_membership_too(database, subscriptions):
    async with database.transaction() as session:
        await session.execute(
            text("""CREATE TRIGGER reject_op BEFORE INSERT ON subscriptions
            WHEN NEW.operator_id='9' BEGIN SELECT RAISE(ABORT,'aborted'); END""")
        )
    with pytest.raises(IntegrityError):
        await subscriptions.follow(12, "group", ["1", "9", "2"])
    assert await subscriptions.following(12) == set()
    async with database.session() as session:
        assert await session.get(ChatRow, 12) is None


async def test_large_batch_and_routing_use_bounded_sql(database, subscriptions):
    calls = []
    sql_event.listen(
        database.engine.sync_engine, "before_cursor_execute", lambda *args: calls.append(args[2])
    )
    operators = [str(n) for n in range(2200)]
    await subscriptions.follow(1, "private", operators)
    assert len(calls) <= 5
    calls.clear()
    assert await subscriptions.targets(operators) == {1}
    assert len(calls) <= 4
    assert await subscriptions.unfollow(1, operators) == []
    assert await subscriptions.following(1) == set()


async def test_concurrent_follows_do_not_overwrite_one_another(subscriptions):
    await asyncio.gather(*(subscriptions.follow(42, "private", [str(i)]) for i in range(8)))
    assert await subscriptions.following(42) == {str(i) for i in range(8)}


@pytest.mark.parametrize("targets", [{-100}, {-100, -200}])
async def test_send_retries_migration_once_without_duplicate_recipient(subscriptions, targets):
    await subscriptions.follow(-100, "group", ["42"])

    async def send(chat):
        if chat == -100:
            raise ChatMigrated(-200)

    sender = AsyncMock(side_effect=send)
    assert await send_to_chats(subscriptions, targets, sender) == (1, 0)
    assert [c.args for c in sender.await_args_list].count((-200,)) == 1
    assert await subscriptions.targets() == {-200}


@pytest.fixture
def chain_event():
    return Event(
        "Deposit",
        {
            "number": 2**256 - 1,
            "nested": AttributeDict({"bytes": b"\x00\x01", "hex": HexBytes("0xff")}),
            "sequence": ([1, "test"], ["bytes", "ff"], [], ()),
        },
        1,
        HexBytes("0x0123"),
        "0x" + "01" * 20,
        3,
        0,
    )


async def test_typed_event_roundtrip_and_replay_are_scoped_per_buffer(
    chain_state, database, chain_event
):
    for name in ("a", "b", "a"):
        await chain_state.append([BufferedEvent(chain_event, name)])
    await database.close()
    await database.open(123)
    for name in ("a", "b"):
        (restored,), _ = await chain_state.digest(name, 1)
        assert restored == chain_event
        assert type(restored.args["nested"]["bytes"]) is bytes
        assert type(restored.args["nested"]["hex"]) is HexBytes


async def test_mixed_digest_and_window_replay_uses_one_bulk_insert(
    chain_state, database, chain_event
):
    aggregator = NodeOperatorEventAggregator(
        AggregationGroups.VALIDATOR_WITHDRAWALS, frozenset({"Deposit"})
    )
    events = [replace(chain_event, args={"nodeOperatorId": 7}, log_index=n) for n in range(500)]
    batch = [
        BufferedEvent(event, "daily")
        if i % 2
        else BufferedEvent(event, aggregator.group.name, aggregator.window_for(event))
        for i, event in enumerate(events)
    ]
    calls = []
    sql_event.listen(
        database.engine.sync_engine, "before_cursor_execute", lambda *args: calls.append(args[2])
    )
    await chain_state.append(batch)
    assert sum("INSERT INTO pending_events" in statement for statement in calls) == 1
    assert (await chain_state.digest("daily", 1))[0] == tuple(events[1::2])
    ((window, _),) = await chain_state.ready_windows(5)
    assert window.events == tuple(events[::2])


async def test_failed_window_handoff_survives_restart_and_keeps_checkpoint(
    chain_state, database, chain_event
):
    await chain_state.checkpoint(0)
    aggregator = NodeOperatorEventAggregator(
        AggregationGroups.VALIDATOR_WITHDRAWALS, frozenset({"Deposit"})
    )
    sink = AsyncMock(side_effect=RuntimeError("handoff"))
    adapter = SimpleNamespace(
        event_handlers={
            "Deposit": EventHandler(
                "Deposit", notification=AsyncMock(), aggregation_group=aggregator.group
            )
        },
        event_aggregators=lambda: (aggregator,),
    )
    service = EventProcessor(
        state=chain_state,
        emit_notification=sink,
        module_adapter=adapter,
    )
    events = [
        replace(chain_event, args={"nodeOperatorId": 1}, block=n, log_index=n) for n in [1, 4, 5, 6]
    ]
    for batch in (events[:2], events[1:], events):
        await service.handle_events(batch)
    assert chain_state.pending_windows == 2
    with pytest.raises(RuntimeError, match="handoff"):
        await service.handle_block(Block(5))
    await database.close()
    await database.open(123)
    state = ChainState(database)
    await state.load()
    assert (state.processed_block, state.pending_windows) == (0, 2)
    sink.side_effect = None
    await EventProcessor(
        state=state,
        emit_notification=sink,
        module_adapter=adapter,
    ).handle_block(Block(5))
    assert sink.await_args.args[0].source_events == tuple(events[:3])
    assert (state.processed_block, state.pending_windows) == (5, 1)
    assert (await state.ready_windows(10))[0][0].events == (events[3],)


async def test_digest_deletion_and_job_marker_rollback_together(chain_state, database, chain_event):
    from datetime import UTC, datetime

    due = datetime(2026, 1, 1, tzinfo=UTC)
    name = DigestGroups.DEPOSITED_SIGNING_KEYS
    processor = EventProcessor(
        state=chain_state,
        emit_notification=AsyncMock(),
        module_adapter=SimpleNamespace(
            event_handlers={
                "Deposit": EventHandler("Deposit", notification=AsyncMock(), digest_name=name)
            },
            event_aggregators=tuple,
        ),
    )
    await processor.handle_events([chain_event])
    async with database.transaction() as session:
        await session.execute(
            text("""CREATE TRIGGER fail_job BEFORE UPDATE ON chain_state
            BEGIN SELECT RAISE(ABORT,'failed'); END""")
        )
    with pytest.raises(IntegrityError):
        await processor.flush_digest(name, 1, due)
    assert await chain_state.digest_due(name, due)
    assert (await chain_state.digest(name, 1))[0] == (chain_event,)
