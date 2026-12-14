import logging
from typing import TYPE_CHECKING

from telegram import InlineKeyboardMarkup, Update

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from sentinel.app.context import BotContext


def is_admin(user_id: int, context: "BotContext") -> bool:
    """Return True if the given Telegram user_id is registered as an admin."""
    return user_id in context.runtime.config.admin_ids


async def reply_with_markup(
    update: Update,
    context: "BotContext",
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    message = update.message
    if message is not None:
        await message.reply_text(text, reply_markup=reply_markup)
        return

    chat = update.effective_chat
    if chat is not None:
        await context.bot.send_message(chat_id=chat.id, text=text, reply_markup=reply_markup)
        return

    logger.warning("Cannot send reply for update without message or chat: %s", update)
