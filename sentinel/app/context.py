"""Custom context for telegram handlers with convenient runtime access."""

from __future__ import annotations

from collections.abc import MutableMapping
from typing import Any, TYPE_CHECKING

from telegram.ext import ContextTypes

from sentinel.app.application import SentinelApplication
from sentinel.app.storage import BotStorage, BotStorageCache, ChatStorage

if TYPE_CHECKING:
    from sentinel.app.runtime import BotRuntime


class BotContext(ContextTypes.DEFAULT_TYPE):
    """Extend the default context with shortcuts for runtime and bot/chat storage."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._runtime: BotRuntime | None = None
        self._bot_storage_cache = BotStorageCache()
        self._chat_storage_cache: dict[int, ChatStorage] = {}

    @property
    def runtime(self) -> "BotRuntime":
        if self._runtime is None:
            if not isinstance(self.application, SentinelApplication):
                raise RuntimeError("Bot context requires a SentinelApplication")
            self._runtime = self.application.runtime
        return self._runtime

    @property
    def bot_storage(self) -> BotStorage:
        return self._bot_storage_cache.get(self.bot_data)

    def chat_storage(
        self,
        chat_data: MutableMapping[str, Any] | None = None,
    ) -> ChatStorage:
        data = chat_data if chat_data is not None else self.chat_data
        if data is None:
            raise RuntimeError("Chat storage requested without chat data")
        key = id(data)
        cached = self._chat_storage_cache.get(key)
        if cached is not None:
            return cached
        storage = ChatStorage(data)
        self._chat_storage_cache[key] = storage
        return storage
