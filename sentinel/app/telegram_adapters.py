import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from telegram import LinkPreviewOptions
from telegram.constants import ParseMode
from telegram.error import ChatMigrated
from telegram.ext import Application, TypeHandler

from sentinel.app.chats import Subscriptions, normalise_node_operator_id
from sentinel.app.dry_run import DryRunDelivery, event_details, routing_report
from sentinel.models import EventNotification
from sentinel.notifications import (
    BroadcastDelivery,
    NotificationDelivery,
    OperatorMessagesDelivery,
    PerChatDelivery,
)

if TYPE_CHECKING:
    from sentinel.app.context import BotContext
    from sentinel.modules.event_engine import EventMessageEngineBase

logger = logging.getLogger(__name__)


class TelegramNotificationSink:
    def __init__(self, application: Application) -> None:
        self._application = application

    async def emit(self, notification: EventNotification) -> None:
        await self._application.update_queue.put(notification)


@dataclass(frozen=True, slots=True)
class MessageRoute:
    chats: set[int]
    message: str
    operators: frozenset[str] | None


async def resolve_routes(
    delivery: NotificationDelivery, subscriptions: Subscriptions
) -> AsyncIterator[MessageRoute]:
    """Read one routing snapshot. Release the session before rendering or sending."""
    if isinstance(delivery, BroadcastDelivery):
        chats = (
            await subscriptions.active_chats()
            if delivery.operator_ids is None
            else await subscriptions.targets(delivery.operator_ids)
        )
        yield MessageRoute(chats, delivery.message, delivery.operator_ids)
        return

    operators = (
        delivery.messages.keys()
        if isinstance(delivery, OperatorMessagesDelivery)
        else delivery.operator_ids
    )
    matches = await subscriptions.by_operator(operators)
    if isinstance(delivery, OperatorMessagesDelivery):
        for operator, message in delivery.messages.items():
            yield MessageRoute(
                matches.get(normalise_node_operator_id(operator), set()),
                message,
                frozenset({operator}),
            )
    else:
        by_chat: dict[int, set[str]] = {}
        for operator in delivery.operator_ids:
            for chat in matches.get(normalise_node_operator_id(operator), ()):
                by_chat.setdefault(chat, set()).add(operator)
        for chat, ids in by_chat.items():
            matched = frozenset(ids)
            for message in delivery.render(matched):
                yield MessageRoute({chat}, message, matched)


async def send_to_chats(
    subscriptions: Subscriptions, chats: Iterable[int], send: Callable[[int], Awaitable[None]]
) -> tuple[int, int]:
    """Retry a group upgrade once, without doubling an existing destination."""
    targets = set(chats)
    sent = failed = 0
    for chat_id in sorted(targets):
        try:
            try:
                await send(chat_id)
            except ChatMigrated as exc:
                target = await subscriptions.migrate_chat(chat_id, exc.new_chat_id)
                if target in targets:
                    continue
                targets.add(target)
                await send(target)
            sent += 1
        except Exception:
            logger.exception("Error sending message to chat %s", chat_id)
            failed += 1
    return sent, failed


class TelegramNotificationHandler:
    """Deliver EventNotification updates to Telegram chats."""

    def __init__(
        self,
        application: Application,
        event_messages_provider: Callable[[], "EventMessageEngineBase"],
        *,
        dry_run: DryRunDelivery | None = None,
    ) -> None:
        self._dry_run = dry_run
        self.application = application
        self._event_messages_provider = event_messages_provider

    async def handle_event_log(self, event: EventNotification, context: "BotContext") -> None:
        try:
            plan = await self._event_messages_provider().get_notification_plan(event)
            if plan is None:
                return

            sent_messages = 0
            results: list[tuple[MessageRoute, int]] = []
            async for route in resolve_routes(plan.delivery, context.runtime.subscriptions):
                sent = await self._send_to_chats(route.chats, route.message, context)
                sent_messages += sent
                if self._dry_run is not None:
                    results.append((route, sent))
        except Exception as exc:
            if self._dry_run is not None:
                await self._dry_run.render_failure(event, exc)
            raise

        if sent_messages:
            logger.info(
                "Notification handled on the block %s: %s; Messages sent: %s",
                event.block,
                event.readable(),
                sent_messages,
                extra={
                    "event_name": event.event,
                    "block": event.block,
                    "source_event_count": len(event.source_events),
                    "sent_messages": sent_messages,
                },
            )

        if self._dry_run is not None:
            await self._preview_event(event, plan.delivery, results, self._dry_run)

    @staticmethod
    async def _preview_event(
        event: EventNotification,
        delivery: NotificationDelivery,
        results: list[tuple[MessageRoute, int]],
        dry_run: DryRunDelivery,
    ) -> None:
        details = event_details(event)
        if isinstance(delivery, PerChatDelivery):
            chats = {chat for route, _ in results for chat in route.chats}
            report = routing_report(
                f"{details}\nStrategy: Per chat",
                delivery.operator_ids,
                subscribers=len(chats),
                planned=len(results),
                variants=len({route.message for route, _ in results}),
                sent=sum(sent for _, sent in results),
            )
            try:
                messages = delivery.render(delivery.operator_ids)
            except Exception as exc:
                logger.exception("Dry-run rendering for all operators failed")
                await dry_run.render_failure(event, exc)
                return
            for message in messages:
                await dry_run.preview(message, report)
        else:
            strategy = (
                "Per operator" if isinstance(delivery, OperatorMessagesDelivery) else "Broadcast"
            )
            for route, sent in results:
                count = len(route.chats)
                report = routing_report(
                    f"{details}\nStrategy: {strategy}",
                    route.operators,
                    subscribers=count,
                    planned=count,
                    variants=int(count > 0),
                    sent=sent,
                )
                await dry_run.preview(route.message, report)

    @staticmethod
    async def _send_to_chats(chats: set[int], message: str, context: "BotContext") -> int:
        async def send(chat_id: int) -> None:
            await context.bot.send_message(
                chat_id=chat_id,
                text=message,
                parse_mode=ParseMode.MARKDOWN_V2,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )

        sent, _ = await send_to_chats(context.runtime.subscriptions, chats, send)
        return sent

    def register_handlers(self) -> None:
        """Attach type handlers for event updates to the application."""
        self.application.add_handler(
            TypeHandler(EventNotification, self.handle_event_log, block=False)
        )
