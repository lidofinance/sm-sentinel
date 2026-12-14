from typing import TYPE_CHECKING

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update

from sentinel.handlers.admin.common import admin_only
from sentinel.handlers.state import Callback, States
from sentinel.handlers.utils import get_active_subscription_counts, get_subscription_totals

if TYPE_CHECKING:
    from sentinel.app.context import BotContext


@admin_only(failure_state=States.WELCOME)
async def admin_menu(update: Update, context: "BotContext") -> States:
    query = update.callback_query
    if query is None:
        return States.ADMIN
    await query.answer()
    texts = context.runtime.module_adapter.texts
    keyboard = [
        [
            InlineKeyboardButton(
                texts.ADMIN_BUTTON_SUBSCRIPTIONS, callback_data=Callback.ADMIN_SUBSCRIPTIONS.value
            )
        ],
        [
            InlineKeyboardButton(
                texts.ADMIN_BUTTON_BROADCAST, callback_data=Callback.ADMIN_BROADCAST.value
            )
        ],
        [InlineKeyboardButton(texts.BUTTON_BACK, callback_data=Callback.BACK.value)],
    ]
    title = texts.ADMIN_MENU_TEXT
    if context.runtime.config.dry_run:
        chat_id = query.from_user.id
        chats = context.bot_storage.dry_run_chats
        if query.data == f"{Callback.ADMIN_DRY_RUN}:1":
            chats.add(chat_id)
        elif query.data == f"{Callback.ADMIN_DRY_RUN}:0":
            chats.remove(chat_id)
        enabled = chats.contains(chat_id)
        title += "\n🧪 Dry run previews • Subscribers and broadcasts stay active."
        keyboard.insert(
            -1,
            [
                InlineKeyboardButton(
                    "Stop receiving all alerts" if enabled else "Receive all alerts",
                    callback_data=f"{Callback.ADMIN_DRY_RUN}:{int(not enabled)}",
                )
            ],
        )
    await query.edit_message_text(text=title, reply_markup=InlineKeyboardMarkup(keyboard))
    return States.ADMIN


@admin_only(failure_state=States.WELCOME)
async def subscriptions(update: Update, context: "BotContext"):
    query = update.callback_query
    if query is not None:
        await query.answer()

    chat = update.effective_chat
    if chat is None:
        return States.ADMIN if query is not None else States.WELCOME
    chat_id = chat.id

    counts = get_active_subscription_counts(context.bot_storage)

    if not counts:
        full_text = "No active subscriptions."
    else:
        total_subscribers, active_node_operators = get_subscription_totals(context.bot_storage)

        def sort_key(k: str):
            return (0, int(k)) if k.isdigit() else (1, k)

        subscriber_word = "subscriber" if total_subscribers == 1 else "subscribers"
        node_operator_word = "node operator" if active_node_operators == 1 else "node operators"

        lines = [
            f"Active subscriptions: {total_subscribers} {subscriber_word} across "
            f"{active_node_operators} {node_operator_word}."
        ]
        for no_id in sorted(counts.keys(), key=sort_key):
            c = counts[no_id]
            sub_word = "subscriber" if c["total"] == 1 else "subscribers"
            lines.append(
                f"#{no_id}: {c['total']} {sub_word} (users:{c['users']}, groups:{c['groups']}, channels:{c['channels']})"
            )
        full_text = "\n".join(lines)

    texts = context.runtime.module_adapter.texts
    back_keyboard = InlineKeyboardMarkup(
        [[InlineKeyboardButton(texts.BUTTON_BACK, callback_data=Callback.BACK.value)]]
    )

    if query is not None:
        await query.edit_message_text(text=full_text, reply_markup=back_keyboard)
        return States.ADMIN

    await context.bot.send_message(chat_id=chat_id, text=full_text, reply_markup=back_keyboard)
    return States.WELCOME
