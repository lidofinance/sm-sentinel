from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from hexbytes import HexBytes
from sentinel.app.dry_run import DryRunDelivery
from sentinel.app.telegram_adapters import TelegramNotificationHandler
from sentinel.app.telegram_bot import SentinelBot
from sentinel.config import load_config_from_env
from sentinel.handlers import build_conversation_handler
from sentinel.handlers.admin import admin_menu
from sentinel.handlers.state import Callback, States
from sentinel.models import Event, EventNotification
from sentinel.notifications import NotificationPlan
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import ExtBot


def test_dry_run_requires_explicit_deployment_setting(monkeypatch):
    monkeypatch.setenv("WEB3_SOCKET_PROVIDERS", "wss://example.invalid")
    monkeypatch.setenv("MODULE_ADDRESS", "0x1")
    monkeypatch.delenv("DRY_RUN", raising=False)
    assert not load_config_from_env().dry_run
    monkeypatch.setenv("DRY_RUN", "true")
    assert load_config_from_env().dry_run
    monkeypatch.setenv("DRY_RUN", "typo")
    with pytest.raises(RuntimeError, match="DRY_RUN"):
        load_config_from_env()


@pytest.mark.parametrize(
    "enabled,admin,private",
    [(True, True, True), (True, False, True), (True, True, False), (False, True, True)],
)
async def test_admin_opt_in_requires_flag_and_private_admin_chat(
    enabled, admin, private, subscriptions
):
    texts = SimpleNamespace(
        ADMIN_MENU_TEXT="Admin",
        ADMIN_BUTTON_SUBSCRIPTIONS="Subscriptions",
        ADMIN_BUTTON_BROADCAST="Broadcast",
        BUTTON_BACK="Back",
        ADMIN_PRIVATE_CHAT_REQUIRED="Private only",
    )
    context = SimpleNamespace(
        runtime=SimpleNamespace(
            config=SimpleNamespace(dry_run=enabled, admin_ids={42} if admin else set()),
            subscriptions=subscriptions,
            module_adapter=SimpleNamespace(texts=texts),
        ),
        bot=AsyncMock(),
    )
    user = SimpleNamespace(id=42)
    query = SimpleNamespace(
        from_user=user,
        data=f"{Callback.ADMIN_DRY_RUN}:1",
        message=None,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    update = SimpleNamespace(
        callback_query=query,
        effective_user=user,
        effective_chat=SimpleNamespace(
            id=42 if private else -1, type="private" if private else "group"
        ),
    )
    actions = build_conversation_handler(dry_run=enabled).states[States.ADMIN]
    assert any(h.pattern.match(query.data) for h in actions) == enabled
    await admin_menu(update, context)
    allowed = enabled and admin and private
    assert await subscriptions.preview_setting(42) is allowed
    assert await subscriptions.targets() == set()
    if admin and private:
        markup = query.edit_message_text.await_args.kwargs["reply_markup"]
        assert (
            any(b.callback_data == "admin_dry_run:0" for row in markup.inline_keyboard for b in row)
            == enabled
        )
    if allowed:
        query.data = "admin_dry_run:0"
        await admin_menu(update, context)
        assert not await subscriptions.preview_setting(42)


async def test_preview_opt_in_does_not_create_membership_or_override_departure(subscriptions):
    await subscriptions.preview_setting(42, True)
    assert await subscriptions.active_chats() == set()
    assert await subscriptions.preview_chats() == {42}
    await subscriptions.membership(42, "private", False)
    assert await subscriptions.preview_chats() == set()
    await subscriptions.membership(42, "private", True)
    assert await subscriptions.preview_chats() == {42}


@pytest.fixture
async def scenario(monkeypatch, subscriptions):
    for chat, ops in ((1, ["1"]), (2, ["1", "2"]), (3, ["2"]), (99, ["1"])):
        await subscriptions.follow(chat, "private", ops)
    await subscriptions.membership(99, "private", False)
    for chat in (42, 43):
        await subscriptions.preview_setting(chat, True)
    sent = AsyncMock(return_value=SimpleNamespace(message_id=7, is_topic_message=False))
    monkeypatch.setattr(ExtBot, "send_message", sent)
    bot = SentinelBot("123:TEST")
    engine = SimpleNamespace(get_notification_plan=AsyncMock())
    handler = TelegramNotificationHandler(
        SimpleNamespace(), lambda: engine, dry_run=DryRunDelivery(bot, subscriptions, {42})
    )
    event = EventNotification(
        tuple(Event("Keys", {}, block, HexBytes("0xff"), "0x1", 0, 0) for block in (101, 105))
    )
    context = SimpleNamespace(runtime=SimpleNamespace(subscriptions=subscriptions), bot=bot)
    return SimpleNamespace(handler=handler, context=context, event=event, sent=sent, engine=engine)


@pytest.mark.parametrize(
    "plan,expected",
    [
        (NotificationPlan.broadcast("*Everyone*"), [("*Everyone*", 3, 1)]),
        (NotificationPlan.broadcast_to_operators("Unfollowed", [9]), [("Unfollowed", 0, 0)]),
        (NotificationPlan.per_operator({1: "One", 9: "Nine"}), [("One", 2, 1), ("Nine", 0, 0)]),
        (
            NotificationPlan.per_chat([1, 2, 9], lambda ids: (",".join(sorted(ids)),)),
            [("1,2,9", 3, 3)],
        ),
    ],
)
async def test_preview_uses_all_operators_and_reports_actual_routing(scenario, plan, expected):
    scenario.engine.get_notification_plan.return_value = plan
    await scenario.handler.handle_event_log(scenario.event, scenario.context)
    subscriber_calls = [c for c in scenario.sent.await_args_list if c.args[0] != 42]
    assert len(subscriber_calls) == sum(count for _, count, _ in expected)
    if expected[0][0] == "1,2,9":
        assert {c.args[0]: c.args[1] for c in subscriber_calls} == {1: "1", 2: "1,2", 3: "2"}
    calls = [c for c in scenario.sent.await_args_list if c.args[0] == 42]
    assert len(calls) == 2 * len(expected)
    for (message, count, variants), original, reply in zip(
        expected, calls[::2], calls[1::2], strict=True
    ):
        assert original.args[:2] == (42, message)
        assert original.args[2] == ParseMode.MARKDOWN_V2
        assert reply.args[0] == 42
        assert reply.kwargs["reply_parameters"].message_id == 7
        report = reply.args[1]
        assert "Block: 101–105" in report
        assert "Source events: 2" in report
        assert f"Eligible chats: {count}" in report
        assert f"Planned messages: {count}" in report
        assert f"Sent to subscribers: {count}" in report
        assert f"Unique message texts: {variants}" in report
        if not count:
            assert "No subscribers" in report


async def test_dry_run_without_opt_in_still_renders_unfollowed_events(scenario):
    await scenario.context.runtime.subscriptions.preview_setting(42, False)
    render = Mock(return_value=("zero",))
    scenario.engine.get_notification_plan.return_value = NotificationPlan.per_chat([9], render)
    await scenario.handler.handle_event_log(scenario.event, scenario.context)
    render.assert_called_once_with(frozenset({"9"}))
    scenario.sent.assert_not_awaited()


async def test_preview_reports_actual_telegram_split_and_replies_to_first_part(scenario):
    scenario.engine.get_notification_plan.return_value = NotificationPlan.broadcast("x" * 5000)
    await scenario.handler.handle_event_log(scenario.event, scenario.context)
    first, second, reply = [c for c in scenario.sent.await_args_list if c.args[0] == 42]
    assert first.args[1] + second.args[1] == "x" * 5000
    assert "Preview parts: 2" in reply.args[1]
    assert reply.kwargs["reply_parameters"].message_id == 7


@pytest.mark.parametrize("render_failure", [True, False])
async def test_dry_run_reports_failures_without_raw_errors(scenario, render_failure):
    if render_failure:
        scenario.engine.get_notification_plan.side_effect = ValueError("private details")
        with pytest.raises(ValueError):
            await scenario.handler.handle_event_log(scenario.event, scenario.context)
    else:
        scenario.engine.get_notification_plan.return_value = (
            NotificationPlan.broadcast_to_operators("test", [9])
        )
        scenario.sent.side_effect = [BadRequest("private details"), None]
        await scenario.handler.handle_event_log(scenario.event, scenario.context)
    report = scenario.sent.await_args.args[1]
    assert "Block: 101" in report and "Event: Keys" in report
    assert ("ValueError" if render_failure else "BadRequest") in report
    assert "private details" not in report


async def test_subscriptions_work_without_an_admin_watching(scenario):
    await scenario.context.runtime.subscriptions.preview_setting(42, False)
    scenario.engine.get_notification_plan.return_value = NotificationPlan.broadcast_to_operators(
        "test", [1]
    )
    await scenario.handler.handle_event_log(scenario.event, scenario.context)
    assert {c.args[:2] for c in scenario.sent.await_args_list} == {(1, "test"), (2, "test")}


async def test_admin_subscription_is_independent_from_preview_and_report(scenario):
    await scenario.context.runtime.subscriptions.follow(42, "private", ["9"])
    scenario.engine.get_notification_plan.return_value = NotificationPlan.broadcast_to_operators(
        "test", [9]
    )
    await scenario.handler.handle_event_log(scenario.event, scenario.context)
    ordinary, preview, report = scenario.sent.await_args_list
    assert ordinary.args[:2] == preview.args[:2] == (42, "test")
    assert "Sent to subscribers: 1" in report.args[1]


async def test_report_distinguishes_planned_from_successful_sends(scenario):
    scenario.engine.get_notification_plan.return_value = NotificationPlan.broadcast_to_operators(
        "test", [1]
    )
    scenario.sent.side_effect = [BadRequest("failed"), None, SimpleNamespace(message_id=7), None]
    await scenario.handler.handle_event_log(scenario.event, scenario.context)
    report = scenario.sent.await_args.args[1]
    assert "Planned messages: 2" in report
    assert "Sent to subscribers: 1" in report
