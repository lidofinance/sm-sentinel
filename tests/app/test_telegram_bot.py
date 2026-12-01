import json
from urllib.parse import parse_qs

import httpx
import pytest
from telegram import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    MessageEntity,
)
from telegram.constants import MessageLimit, ParseMode
from telegram.ext import AIORateLimiter
from telegram.request import HTTPXRequest

from sentinel.app.telegram_bot import SentinelBot
from sentinel.modules.formatting import Bold, Code, TextLink, markdown

CHAT = {"id": -100123, "type": "supergroup"}


@pytest.fixture
async def telegram():
    calls = []

    def handle(request):
        endpoint = request.url.path.rsplit("/", 1)[-1]
        data = {key: values[0] for key, values in parse_qs(request.content.decode()).items()}
        calls.append((endpoint, data))
        result = {
            "message_id": int(data.get("message_id", len(calls))),
            "chat": CHAT,
            "date": 0,
            "text": data.get("text"),
        }
        if endpoint == "editMessageText":
            result.update(is_topic_message=True, message_thread_id=12)
        return httpx.Response(200, json={"ok": True, "result": result})

    async with HTTPXRequest(httpx_kwargs={"transport": httpx.MockTransport(handle)}) as request:
        yield SentinelBot("123:TEST", request=request, rate_limiter=AIORateLimiter()), calls


def _entity_text(data, entity):
    start = entity["offset"] * 2
    end = start + entity["length"] * 2
    return data["text"].encode("utf-16-le")[start:end].decode("utf-16-le")


async def test_long_markdown_delivery_preserves_all_text_and_entities(telegram):
    bot, calls = telegram
    heading = "🚨 " + "x_* " * 1200
    label = "Link 😀 " * 800
    url = "https://example.com/operator(a)"
    code = "value `x`"
    text = markdown(Bold(heading), "\n", TextLink(label, url=url), "\n", Code(code))

    await bot.send_message(CHAT["id"], text, parse_mode=ParseMode.MARKDOWN_V2)

    assert len(calls) > 2
    rendered = {"bold": [], "text_link": [], "code": []}
    for endpoint, data in calls:
        assert endpoint == "sendMessage"
        assert "parse_mode" not in data
        assert len(data["text"].encode("utf-16-le")) // 2 <= MessageLimit.MAX_TEXT_LENGTH
        for entity in json.loads(data.get("entities", "[]")):
            rendered[entity["type"]].append(_entity_text(data, entity))
            if entity["type"] == "text_link":
                assert entity["url"] == url
    assert "".join(data["text"] for _, data in calls) == f"{heading}\n{label}\n{code}"
    assert {kind: "".join(parts) for kind, parts in rendered.items()} == {
        "bold": heading,
        "text_link": label,
        "code": code,
    }


async def test_escaped_markdown_with_short_visible_text_stays_one_message(telegram):
    bot, calls = telegram
    text = "._" * 1500

    await bot.send_message(CHAT["id"], markdown(Bold(text)), parse_mode=ParseMode.MARKDOWN_V2)

    assert len(calls) == 1
    _, data = calls[0]
    assert data["text"] == text
    assert json.loads(data["entities"]) == [{"length": 3000, "offset": 0, "type": "bold"}]


async def test_reply_in_forum_keeps_topic_and_attaches_keyboard_once(telegram):
    bot, calls = telegram
    message = Message.de_json(
        {
            "message_id": 7,
            "date": 0,
            "chat": CHAT,
            "is_topic_message": True,
            "message_thread_id": 12,
        },
        bot,
    )
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("Back", callback_data="back")]])
    text = "😀" * 2050

    sent = await message.reply_text(text, reply_markup=keyboard)

    assert sent.message_id == 1
    assert [endpoint for endpoint, _ in calls] == ["sendMessage", "sendMessage"]
    assert "".join(data["text"] for _, data in calls) == text
    assert all(data["message_thread_id"] == "12" for _, data in calls)
    assert "reply_markup" in calls[0][1]
    assert "reply_markup" not in calls[1][1]


async def test_existing_entities_are_rebased_without_splitting_an_emoji(telegram):
    bot, calls = telegram
    prefix = "A" * (MessageLimit.MAX_TEXT_LENGTH - 1)
    suffix = "😀tail"
    entity = MessageEntity(MessageEntity.BOLD, offset=len(prefix), length=6)

    await bot.send_message(CHAT["id"], prefix + suffix, entities=[entity])

    assert [data["text"] for _, data in calls] == [prefix, suffix]
    assert json.loads(calls[1][1]["entities"]) == [{"length": 6, "offset": 0, "type": "bold"}]


async def test_callback_edit_sends_continuation_in_the_same_forum_topic(telegram):
    bot, calls = telegram
    query = CallbackQuery.de_json(
        {
            "id": "test",
            "chat_instance": "test",
            "from": {"id": 12, "first_name": "Operator", "is_bot": False},
            "message": {"message_id": 7, "date": 0, "chat": CHAT},
        },
        bot,
    )
    text = "A" * 3000 + "\n" + "B" * 2000
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("Back", callback_data="back")]])

    edited = await query.edit_message_text(text, reply_markup=keyboard)

    assert edited.message_id == 7
    assert [endpoint for endpoint, _ in calls] == ["editMessageText", "sendMessage"]
    assert calls[0][1]["text"] == "A" * 3000 + "\n"
    assert calls[1][1]["text"] == "B" * 2000
    assert calls[1][1]["message_thread_id"] == "12"
    assert "reply_markup" in calls[0][1]
    assert "reply_markup" not in calls[1][1]


async def test_copy_message_leaves_existing_telegram_content_to_telegram(telegram):
    bot, calls = telegram

    await bot.copy_message(chat_id=CHAT["id"], from_chat_id=123, message_id=42)

    assert [endpoint for endpoint, _ in calls] == ["copyMessage"]
    assert calls[0][1] == {"chat_id": str(CHAT["id"]), "from_chat_id": "123", "message_id": "42"}
