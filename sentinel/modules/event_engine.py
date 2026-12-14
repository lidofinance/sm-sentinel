from collections.abc import Callable
from typing import ClassVar

from sentinel.config import get_config
from sentinel.models import Event, EventHandler, EventNotification
from sentinel.modules.base import BaseModuleAdapter
from sentinel.notifications import BroadcastDelivery, NotificationPlan

MessageTemplate = Callable[..., str]


class EventMessageEngineBase:
    event_handlers: ClassVar[dict[str, EventHandler]]
    event_messages: ClassVar[dict[str, MessageTemplate]]

    def __init__(self, module_adapter: BaseModuleAdapter) -> None:
        self.cfg = get_config()
        self.module_adapter = module_adapter
        self.chain = module_adapter.chain

    async def get_notification_plan(self, event: EventNotification):
        handler = self.event_handlers.get(event.event)
        notification = handler.enabled_notification if handler is not None else None
        if notification is None:
            return None
        async with self.chain:
            result = await notification(self, event)

        if result is None:
            return None

        plan = (
            result if isinstance(result, NotificationPlan) else NotificationPlan.broadcast(result)
        )

        delivery = plan.delivery
        if isinstance(delivery, BroadcastDelivery):
            if delivery.operator_ids is None and "nodeOperatorId" in event.args:
                return NotificationPlan.broadcast_to_operators(
                    delivery.message,
                    {event.args["nodeOperatorId"]},
                )

        return plan

    async def event_footer(self, event: Event) -> str:
        raise NotImplementedError

    def transaction_link(self, event: Event) -> str:
        return self.cfg.explorers.transaction("0x" + event.tx.hex())

    def block_link(self, block: int) -> str:
        return self.cfg.explorers.block(block)

    def to_hex(self, value) -> str:
        return self.chain.w3.to_hex(value)

    def validator_link(self, pubkey) -> tuple[str, str]:
        key = self.to_hex(pubkey)
        return key, self.cfg.explorers.validator(key)

    def _require_message_template(self, event_name: str) -> MessageTemplate:
        template = self.event_messages.get(event_name)
        if template is None:
            raise RuntimeError(f"Missing message template for event {event_name}")
        return template
