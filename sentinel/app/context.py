"""Telegram context for access to the application runtime."""

from typing import TYPE_CHECKING

from telegram.ext import ContextTypes

from sentinel.app.application import SentinelApplication

if TYPE_CHECKING:
    from sentinel.app.runtime import BotRuntime


class BotContext(ContextTypes.DEFAULT_TYPE):
    @property
    def runtime(self) -> "BotRuntime":
        if not isinstance(self.application, SentinelApplication):
            raise RuntimeError("Bot context requires a SentinelApplication")
        return self.application.runtime
