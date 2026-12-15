from collections.abc import Sequence
from typing import Any

from telegram import InlineKeyboardMarkup, Message, MessageEntity
from telegram.constants import MessageLimit, ParseMode
from telegram.ext import ExtBot

from sentinel.app.telegram_text import TelegramText, utf16_length

_COMMON_CONTINUATION_OPTIONS = (
    "disable_web_page_preview",
    "link_preview_options",
    "read_timeout",
    "write_timeout",
    "connect_timeout",
    "pool_timeout",
    "rate_limit_args",
)


class SentinelBot(ExtBot):
    """Split oversized chat text through PTB's normal send and edit methods."""

    def _text_parts(
        self, text: str, parse_mode: Any, entities: Sequence[MessageEntity] | None
    ) -> tuple[TelegramText, ...]:
        if utf16_length(text) <= MessageLimit.MAX_TEXT_LENGTH:
            return ()

        # PTB shortcuts use a default value object when no parse mode is supplied.
        if parse_mode is not None and not isinstance(parse_mode, str):
            parse_mode = self.defaults.parse_mode if self.defaults else None
        if parse_mode == ParseMode.MARKDOWN_V2:
            content = TelegramText.from_markdown_v2(text)
        elif parse_mode is None:
            content = TelegramText(text, tuple(entities or ()))
        else:
            return ()
        return content.split(MessageLimit.MAX_TEXT_LENGTH)

    def markdown_part_count(self, text: str) -> int:
        return len(self._text_parts(text, ParseMode.MARKDOWN_V2, None)) or 1

    async def send_message(
        self,
        chat_id: int | str,
        text: str,
        parse_mode: Any = ...,
        entities: Sequence[MessageEntity] | None = None,
        *args: Any,
        **kwargs: Any,
    ) -> Message:
        parts = self._text_parts(text, parse_mode, entities)
        if not parts:
            if parse_mode is ...:
                return await super().send_message(chat_id, text, entities=entities, **kwargs)
            return await super().send_message(chat_id, text, parse_mode, entities, *args, **kwargs)

        first, *rest = parts
        sent = await super().send_message(
            chat_id, first.text, None, first.entities, *args, **kwargs
        )
        continuation = {
            key: value
            for key, value in kwargs.items()
            if key
            not in {
                "reply_markup",
                "reply_parameters",
                "reply_to_message_id",
                "api_kwargs",
                "message_effect_id",
                "suggested_post_parameters",
            }
        }
        if sent.is_topic_message:
            continuation.setdefault("message_thread_id", sent.message_thread_id)
        for part in rest:
            await super().send_message(chat_id, part.text, None, part.entities, **continuation)
        return sent

    async def edit_message_text(
        self,
        text: str,
        chat_id: int | str | None = None,
        message_id: int | None = None,
        inline_message_id: str | None = None,
        parse_mode: Any = ...,
        reply_markup: InlineKeyboardMarkup | None = None,
        entities: Sequence[MessageEntity] | None = None,
        *args: Any,
        **kwargs: Any,
    ) -> Message | bool:
        parts = self._text_parts(text, parse_mode, entities) if chat_id is not None else ()
        if not parts:
            if parse_mode is ...:
                return await super().edit_message_text(
                    text,
                    chat_id,
                    message_id,
                    inline_message_id,
                    reply_markup=reply_markup,
                    entities=entities,
                    **kwargs,
                )
            return await super().edit_message_text(
                text,
                chat_id,
                message_id,
                inline_message_id,
                parse_mode,
                reply_markup,
                entities,
                *args,
                **kwargs,
            )

        first, *rest = parts
        edited = await super().edit_message_text(
            first.text,
            chat_id,
            message_id,
            inline_message_id,
            None,
            reply_markup,
            first.entities,
            *args,
            **kwargs,
        )
        if isinstance(edited, Message) and rest:
            continuation = {
                key: kwargs[key] for key in _COMMON_CONTINUATION_OPTIONS if key in kwargs
            }
            continuation["business_connection_id"] = edited.business_connection_id
            if edited.is_topic_message:
                continuation["message_thread_id"] = edited.message_thread_id
            for part in rest:
                await super().send_message(
                    edited.chat_id,
                    part.text,
                    parse_mode=None,
                    entities=part.entities,
                    **continuation,
                )
        return edited
