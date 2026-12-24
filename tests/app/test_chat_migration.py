import asyncio
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest
from prometheus_client import CollectorRegistry
from sentinel.app import chats
from sentinel.app.alertmanager_storage import AlertmanagerOutbox
from sentinel.app.chats import AlertmanagerPreferences, ChatMigrationConflict
from sentinel.app.context import BotContext
from sentinel.app.database_models import AlertmanagerDeliveryRow, ChatMigrationRow, ChatRow
from sentinel.handlers.tracking import chat_migration
from sentinel.metrics.alertmanager import AlertmanagerMetrics
from sentinel.services.alertmanager import AlertmanagerDeliveryService
from sqlalchemy import select
from telegram import Update
from telegram.error import ChatMigrated, Forbidden, NetworkError


@pytest.fixture
async def migrated_chat(database, subscriptions, module_adapter_factory):
    await subscriptions.follow(-100, "group", ["42"])
    sender = AsyncMock()
    service = AlertmanagerDeliveryService(
        database=database,
        chain_id=1,
        module_adapter=module_adapter_factory(),
        metrics=AlertmanagerMetrics(CollectorRegistry()),
        source_ids=frozenset({"evm"}),
        send_message=sender,
    )
    async with database.transaction() as session:
        outbox = AlertmanagerOutbox(session)
        await outbox.enqueue_new(
            "evm", "batch", [("42", -100, "first"), ("42", -100, "second")], now=0
        )
    return SimpleNamespace(
        database=database,
        subscriptions=subscriptions,
        sender=sender,
        service=service,
    )


async def pending(database):
    async with database.session() as session:
        return (
            await session.execute(
                select(
                    AlertmanagerDeliveryRow.chat_id,
                    AlertmanagerDeliveryRow.message,
                ).order_by(AlertmanagerDeliveryRow.id)
            )
        ).all()


@pytest.mark.parametrize("trigger", ["update", "error"])
async def test_migration_preserves_whole_queue_and_subscription_routing(migrated_chat, trigger):
    state = migrated_chat
    if trigger == "update":
        context = cast(
            BotContext, SimpleNamespace(runtime=SimpleNamespace(subscriptions=state.subscriptions))
        )
        update = cast(
            Update,
            SimpleNamespace(
                message=SimpleNamespace(
                    chat_id=-100,
                    migrate_to_chat_id=-200,
                    migrate_from_chat_id=None,
                )
            ),
        )
        await chat_migration(update, context)
        await chat_migration(update, context)
    else:
        state.sender.side_effect = ChatMigrated(-200)
        assert await state.service.deliver_one() is True
        state.sender.side_effect = None
        state.sender.reset_mock()
    assert await pending(state.database) == [(-200, "first"), (-200, "second")]
    assert await state.subscriptions.targets({"42"}) == {-200}
    assert await state.subscriptions.following(-200) == {"42"}
    assert await state.service.deliver_one() is True
    assert await state.service.deliver_one() is True
    assert await state.service.deliver_one() is False
    assert [call.args for call in state.sender.await_args_list] == [
        (-200, "first"),
        (-200, "second"),
    ]


async def test_group_opt_outs_survive_chat_migration_and_block_queued_delivery(migrated_chat):
    state = migrated_chat
    async with state.database.transaction() as session:
        preferences = AlertmanagerPreferences(session)
        await preferences.set_enabled(-100, "evm", enabled=False, default_enabled=True)
        await preferences.set_enabled(-100, "shared", enabled=False, default_enabled=True)
        await preferences.set_enabled(-100, "on", enabled=True, default_enabled=True)
        await preferences.set_enabled(-100, "other", enabled=True, default_enabled=True)
        await preferences.set_enabled(-200, "shared", enabled=False, default_enabled=True)
        await preferences.set_enabled(-200, "other", enabled=False, default_enabled=True)

    await state.subscriptions.migrate_chat(-100, -200)
    await state.subscriptions.migrate_chat(-100, -200)

    async with state.database.session() as session:
        preferences = AlertmanagerPreferences(session)
        assert await preferences.for_chat(-100) == await preferences.for_chat(-200)
        assert await preferences.for_chat(-200) == {
            "evm": False,
            "shared": False,
            "other": False,
            "on": True,
        }
    while await state.service.deliver_one():
        pass
    assert await pending(state.database) == []
    state.sender.assert_not_awaited()


@pytest.mark.parametrize(
    "error", [None, Forbidden("old chat gone"), NetworkError("connection lost")]
)
async def test_inflight_delivery_cannot_delete_migrated_queue(migrated_chat, error):
    state = migrated_chat
    started, release = asyncio.Event(), asyncio.Event()

    async def send(chat, message):
        started.set()
        await release.wait()
        if error is not None:
            raise error

    state.sender.side_effect = send
    delivery = asyncio.create_task(state.service.deliver_one())
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        await asyncio.wait_for(state.subscriptions.migrate_chat(-100, -200), timeout=2)
        release.set()
        await delivery
        assert await pending(state.database) == [(-200, "first"), (-200, "second")]
        state.sender.side_effect = None
        state.sender.reset_mock()
        assert await state.service.deliver_one() is True
        assert await state.service.deliver_one() is True
        assert [call.args for call in state.sender.await_args_list] == [
            (-200, "first"),
            (-200, "second"),
        ]
    finally:
        delivery.cancel()
        await asyncio.gather(delivery, return_exceptions=True)


async def test_stale_callback_and_repeated_migration_cannot_restore_an_unfollow(migrated_chat):
    state = migrated_chat
    await state.subscriptions.migrate_chat(-100, -200)
    await state.database.close()
    await state.database.open(123)
    assert await state.subscriptions.unfollow(-100, ["42"]) == []
    await state.subscriptions.migrate_chat(-100, -200)
    assert await state.subscriptions.targets() == set()
    assert await state.service.deliver_one()
    state.sender.assert_not_awaited()
    async with state.database.transaction() as session:
        prefs = AlertmanagerPreferences(session)
        await prefs.set_enabled(-100, "evm", enabled=False, default_enabled=True)
        assert await prefs.for_chat(-200) == {"evm": False}
    await state.subscriptions.follow(-100, "group", ["7"])
    assert await state.subscriptions.targets() == {-200}
    assert await state.subscriptions.following(-200) == {"7"}


async def test_alias_chain_rejects_reversals_and_conflicts(subscriptions):
    await subscriptions.follow(-10, "group", ["1"])
    await subscriptions.migrate_chat(-10, -20)
    await subscriptions.migrate_chat(-20, -30)
    assert await subscriptions.migrate_chat(-10, -20) == -30
    with pytest.raises(ChatMigrationConflict):
        await subscriptions.migrate_chat(-30, -10)
    with pytest.raises(ChatMigrationConflict):
        await subscriptions.migrate_chat(-10, -40)
    assert await subscriptions.following(-10) == {"1"}
    assert await subscriptions.targets() == {-30}


async def test_failed_queue_migration_rolls_back_journal_and_subscriptions(
    migrated_chat, monkeypatch
):
    state = migrated_chat
    monkeypatch.setattr(
        chats, "move_alertmanager", AsyncMock(side_effect=RuntimeError("write failed"))
    )
    with pytest.raises(RuntimeError, match="write failed"):
        await state.subscriptions.migrate_chat(-100, -200)
    async with state.database.session() as session:
        assert (await session.scalars(select(ChatMigrationRow))).all() == []
    assert await state.subscriptions.targets({"42"}) == {-100}
    assert await pending(state.database) == [(-100, "first"), (-100, "second")]


async def test_cancelled_migration_rolls_back_subscriptions_and_queue(migrated_chat, monkeypatch):
    state = migrated_chat
    entered, release = asyncio.Event(), asyncio.Event()
    original = chats.move_alertmanager

    async def delayed(outbox, old, new):
        await original(outbox, old, new)
        entered.set()
        await release.wait()

    monkeypatch.setattr(chats, "move_alertmanager", delayed)
    task = asyncio.create_task(state.subscriptions.migrate_chat(-100, -200))
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await state.subscriptions.targets({"42"}) == {-100}
        assert await pending(state.database) == [(-100, "first"), (-100, "second")]
        await state.subscriptions.migrate_chat(-100, -200)
        assert await state.subscriptions.targets() == {-200}
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


async def test_conflicting_chat_migration_drops_delivery_without_blocking_queue(migrated_chat):
    state = migrated_chat
    async with state.database.transaction() as session:
        session.add(ChatMigrationRow(old_chat_id=-100, new_chat_id=-200))
    state.sender.side_effect = [ChatMigrated(-300), None]

    assert await state.service.deliver_one() is True
    assert await pending(state.database) == [(-100, "second")]
    assert await state.service.deliver_one() is True
    assert await pending(state.database) == []
    assert [call.args for call in state.sender.await_args_list] == [
        (-100, "first"),
        (-100, "second"),
    ]


async def test_old_follow_after_new_group_departure_does_not_resume_delivery(subscriptions):
    await subscriptions.follow(-10, "group", ["1"])
    await subscriptions.migrate_chat(-10, -20)
    await subscriptions.membership(-20, "supergroup", False)
    await subscriptions.follow(-10, "group", ["2"])
    assert await subscriptions.following(-20) == {"1", "2"}
    assert await subscriptions.targets() == set()
    await subscriptions.membership(-20, "supergroup", True)
    assert await subscriptions.targets() == {-20}


@pytest.mark.parametrize(
    ("kind", "recipients"),
    [(None, {-20}), ("group", set())],
    ids=["imported-with-unknown-membership", "known-departure"],
)
async def test_migration_into_existing_inactive_chat(database, subscriptions, kind, recipients):
    async with database.transaction() as session:
        session.add(ChatRow(chat_id=-20, kind=kind, active=False))
    await subscriptions.follow(-10, "group", ["1"])

    await subscriptions.migrate_chat(-10, -20)

    assert await subscriptions.following(-20) == {"1"}
    assert await subscriptions.targets(["1"]) == recipients
