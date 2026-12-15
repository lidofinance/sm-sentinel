import logging
from typing import TYPE_CHECKING

from telegram import ChatMember, ChatMemberRestricted, Update

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from sentinel.app.context import BotContext


async def chat_migration(update: Update, context: "BotContext") -> None:
    message = update.message
    if message is None:
        return
    if message.migrate_to_chat_id is not None:
        await context.runtime.subscriptions.migrate_chat(
            message.chat_id, message.migrate_to_chat_id
        )
    elif message.migrate_from_chat_id is not None:
        await context.runtime.subscriptions.migrate_chat(
            message.migrate_from_chat_id, message.chat_id
        )


def _is_member(member: ChatMember) -> bool:
    if isinstance(member, ChatMemberRestricted):
        return member.is_member
    return member.status in (ChatMember.MEMBER, ChatMember.OWNER, ChatMember.ADMINISTRATOR)


async def track_chats(update: Update, context: "BotContext") -> None:
    """A membership update can change is_member while the status stays restricted."""
    change = update.my_chat_member
    if change is None:
        return
    active = _is_member(change.new_chat_member)
    if active != _is_member(change.old_chat_member):
        chat = change.chat
        await context.runtime.subscriptions.membership(chat.id, chat.type, active)
        logger.info("Bot membership changed", extra={"chat_id": chat.id, "active": active})
