import re
from bisect import bisect_right
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import accumulate

from telegram import MessageEntity

_ESCAPED_CHARACTER = r"[\x01-\x7e]"
_MARKDOWN_TOKEN = re.compile(
    rf"\\(?P<escaped>{_ESCAPED_CHARACTER})|\]\((?P<url>(?:\\[\s\S]|[^\\)])*)\)|(?P<marker>[\[*\x60])"
)
_MARKDOWN_STYLES = {"*": MessageEntity.BOLD, "\x60": MessageEntity.CODE}


@dataclass(frozen=True, slots=True)
class TelegramText:
    text: str
    entities: tuple[MessageEntity, ...] = ()

    @classmethod
    def from_markdown_v2(cls, text: str) -> "TelegramText":
        """Decode the escaped text, bold, code and links emitted by Sentinel."""
        parts: list[str] = []
        entities: list[MessageEntity] = []
        opened: list[tuple[str, int]] = []
        cursor = offset = 0
        for token in _MARKDOWN_TOKEN.finditer(text):
            literal = text[cursor : token.start()]
            parts.append(literal)
            offset += len(literal)
            cursor = token.end()

            if token["escaped"] is not None:
                parts.append(token["escaped"])
                offset += 1
                continue

            url = token["url"]
            marker = "[" if url is not None else token["marker"]
            closes = opened and opened[-1][0] == marker and (marker != "[" or url is not None)
            if not closes:
                if url is not None:
                    raise ValueError("Unbalanced MarkdownV2 link in Telegram message")
                opened.append((marker, offset))
                continue

            _, start = opened.pop()
            if start == offset:
                continue
            if url is not None:
                target = re.sub(rf"\\({_ESCAPED_CHARACTER})", r"\1", url)
                entities.append(
                    MessageEntity(MessageEntity.TEXT_LINK, start, offset - start, target)
                )
            else:
                entities.append(MessageEntity(_MARKDOWN_STYLES[marker], start, offset - start))

        if opened:
            raise ValueError("Unbalanced MarkdownV2 in Telegram message")
        parts.append(text[cursor:])
        entities.sort(key=lambda entity: (entity.offset, -entity.length))
        plain = "".join(parts)
        return cls(plain, tuple(MessageEntity.adjust_message_entities_to_utf_16(plain, entities)))

    def split(self, limit: int) -> tuple["TelegramText", ...]:
        if utf16_length(self.text) <= limit:
            return (self,)

        offsets = list(accumulate((1 + (ord(char) > 0xFFFF) for char in self.text), initial=0))
        parts: list[TelegramText] = []
        start = 0
        while start < len(self.text):
            end = bisect_right(offsets, offsets[start] + limit) - 1
            if end == start:
                raise ValueError("Telegram text limit is smaller than one character")
            if end < len(self.text):
                newline = self.text.rfind("\n", (start + end) // 2, end)
                if newline >= 0:
                    end = newline + 1
            text = self.text[start:end]
            if text.strip():
                parts.append(
                    TelegramText(text, _slice_entities(self.entities, offsets[start], offsets[end]))
                )
            start = end
        return tuple(parts)


def utf16_length(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _slice_entities(
    entities: Sequence[MessageEntity], start: int, end: int
) -> tuple[MessageEntity, ...]:
    result = []
    for entity in entities:
        left = max(entity.offset, start)
        right = min(entity.offset + entity.length, end)
        if left < right:
            result.append(
                MessageEntity.de_json(
                    {**entity.to_dict(), "offset": left - start, "length": right - left}
                )
            )
    return tuple(result)
