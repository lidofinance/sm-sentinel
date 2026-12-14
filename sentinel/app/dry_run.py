"""Private Telegram previews and routing diagnostics for dry-run deployments."""

import logging
from collections.abc import Callable, Iterable

from telegram import LinkPreviewOptions, ReplyParameters
from telegram.constants import ParseMode

from sentinel.app.storage import BotStorage
from sentinel.app.telegram_bot import SentinelBot
from sentinel.models import EventNotification

logger = logging.getLogger(__name__)


def event_details(event: EventNotification) -> str:
    blocks = [source.block for source in event.source_events]
    first, last = min(blocks), max(blocks)
    span = str(first) if first == last else f"{first}–{last}"
    return f"Event: {event.event}\nBlock: {span}\nSource events: {len(blocks)}"


def routing_report(
    details: str,
    operators: Iterable[str] | None,
    *,
    subscribers: int,
    planned: int,
    variants: int,
    disabled: int | None = None,
    sent: int | None = None,
) -> str:
    ids = sorted(operators) if operators is not None else []
    audience = ", ".join(f"#{value}" for value in ids[:20]) or (
        "All chats" if operators is None else "None"
    )
    if len(ids) > 20:
        audience += f" (+{len(ids) - 20} more)"
    lines = ["🧪 Dry run · Delivery report", details, f"Operators: {audience}", ""]
    if operators is not None:
        lines.append(f"Subscribers: {subscribers}" if subscribers else "No subscribers")
    if disabled is not None:
        lines.append(f"Source disabled: {disabled}")
    lines.extend(
        [
            f"Eligible chats: {subscribers - (disabled or 0)}",
            f"Planned messages: {planned}",
            f"Unique message texts: {variants}",
        ]
    )
    if sent is not None:
        lines.append(f"Sent to subscribers: {sent}")
    else:
        lines.append(f"Queued for subscribers: {planned}")
    return "\n".join(lines)


class DryRunDelivery:
    def __init__(
        self, bot: SentinelBot, storage: Callable[[], BotStorage], admin_ids: set[int]
    ) -> None:
        self._bot = bot
        self._storage = storage
        self._admin_ids = admin_ids

    def recipients(self) -> set[int]:
        return self._storage().dry_run_chats.all() & self._admin_ids

    async def render_failure(self, event: EventNotification, error: Exception) -> None:
        await self.preview(
            None, f"🧪 Dry run · Rendering failed: {type(error).__name__}\n{event_details(event)}"
        )

    async def preview(
        self, message: str | None, report: str, *, audience: frozenset[int] | None = None
    ) -> None:
        recipients = self.recipients()
        if audience is not None:
            recipients.intersection_update(audience)
        for chat_id in recipients:
            try:
                await self._send(chat_id, message, report)
            except Exception:
                logger.warning("Unable to deliver dry-run preview", exc_info=True)

    async def _send(self, chat_id: int, message: str | None, report: str) -> None:
        if chat_id not in self.recipients():
            return
        reply = None
        if message is not None:
            try:
                parts = self._bot.markdown_part_count(message)
                sent = await self._bot.send_message(
                    chat_id=chat_id,
                    text=message,
                    parse_mode=ParseMode.MARKDOWN_V2,
                    link_preview_options=LinkPreviewOptions(is_disabled=True),
                )
                reply = ReplyParameters(
                    message_id=sent.message_id, allow_sending_without_reply=True
                )
                report += f"\nPreview parts: {parts}"
            except Exception as exc:
                # Never relay raw exception text (it may contain RPC credentials).
                logger.warning("Dry-run Telegram preview failed", exc_info=True)
                await self._bot.send_message(
                    chat_id=chat_id,
                    text=f"{report}\nPreview failed: {type(exc).__name__}",
                )
                return
        await self._bot.send_message(chat_id=chat_id, text=report, reply_parameters=reply)
