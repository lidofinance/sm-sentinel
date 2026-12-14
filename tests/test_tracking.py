from types import SimpleNamespace
from typing import cast

import pytest
from sentinel.app.context import BotContext
from sentinel.handlers.tracking import chat_migration, track_chats
from telegram import ChatMember, Update

OLD_CHAT_ID = -100
NEW_CHAT_ID = -100_200


def _migration_message(kind: str):
    if kind == "to":
        return SimpleNamespace(
            chat_id=OLD_CHAT_ID,
            chat=SimpleNamespace(id=OLD_CHAT_ID),
            migrate_to_chat_id=NEW_CHAT_ID,
            migrate_from_chat_id=None,
        )
    return SimpleNamespace(
        chat_id=NEW_CHAT_ID,
        chat=SimpleNamespace(id=NEW_CHAT_ID),
        migrate_to_chat_id=None,
        migrate_from_chat_id=OLD_CHAT_ID,
    )


async def _apply_migrations(context: BotContext, sequence: tuple[str, ...]) -> None:
    for kind in sequence:
        update = cast(Update, SimpleNamespace(message=_migration_message(kind)))
        await chat_migration(update, context)


@pytest.mark.parametrize(
    "sequence",
    [
        ("to", "from"),
        ("from", "to"),
        ("to", "to"),
        ("from", "from"),
    ],
)
async def test_chat_migration_is_idempotent_for_message_order_and_replay(
    sequence,
    database,
    subscriptions,
):
    await subscriptions.follow(OLD_CHAT_ID, "group", ["42"])
    await subscriptions.follow(NEW_CHAT_ID, "supergroup", ["7"])
    context = cast(
        BotContext, SimpleNamespace(runtime=SimpleNamespace(subscriptions=subscriptions))
    )
    await _apply_migrations(context, sequence)
    await database.close()
    await database.open(123)
    assert await subscriptions.following(NEW_CHAT_ID) == {"7", "42"}
    assert await subscriptions.targets() == {NEW_CHAT_ID}
    assert await subscriptions.unfollow(NEW_CHAT_ID, ["42"]) == []
    await _apply_migrations(context, sequence)
    await subscriptions.membership(OLD_CHAT_ID, "group", False)
    assert await subscriptions.following(NEW_CHAT_ID) == {"7"}
    assert await subscriptions.targets(["42"]) == set()
    assert await subscriptions.targets(["7"]) == {NEW_CHAT_ID}


@pytest.mark.parametrize("kind", ["private", "group", "supergroup", "channel"])
async def test_membership_changes_preserve_follows_and_stop_delivery(subscriptions, kind):
    await subscriptions.follow(1, kind, ["42"])
    context = SimpleNamespace(runtime=SimpleNamespace(subscriptions=subscriptions))
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=1, type=kind), effective_user=SimpleNamespace()
    )
    for status, targets in [
        ((ChatMember.MEMBER, ChatMember.LEFT), set()),
        ((ChatMember.LEFT, ChatMember.MEMBER), {1}),
    ]:
        update.my_chat_member = SimpleNamespace(
            chat=update.effective_chat,
            old_chat_member=SimpleNamespace(status=status[0]),
            new_chat_member=SimpleNamespace(status=status[1]),
        )
        await track_chats(update, context)
        assert await subscriptions.targets() == targets
        assert await subscriptions.following(1) == {"42"}


async def test_restricted_membership_changes_without_status_change(subscriptions):
    from unittest.mock import Mock

    from telegram import ChatMemberRestricted

    await subscriptions.follow(-100, "supergroup", ["1"])
    context = SimpleNamespace(runtime=SimpleNamespace(subscriptions=subscriptions))
    update = SimpleNamespace(
        my_chat_member=SimpleNamespace(
            chat=SimpleNamespace(id=-100, type="supergroup"),
            old_chat_member=Mock(spec=ChatMemberRestricted, is_member=True),
            new_chat_member=Mock(spec=ChatMemberRestricted, is_member=False),
        )
    )
    await track_chats(update, context)
    assert await subscriptions.targets() == set()
    assert await subscriptions.following(-100) == {"1"}
