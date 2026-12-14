from collections.abc import Callable, Mapping
from typing import TypeVar

from sentinel.models import EventHandler, EventPredicate, NotificationHandlerFn, StateHandlerFn
from sentinel.modules.aggregation import AggregationGroup
from sentinel.modules.event_engine import MessageTemplate

NotificationFn = TypeVar("NotificationFn", bound=NotificationHandlerFn)


class RegisterEventHandler:
    def __init__(self, registry: dict[str, EventHandler]):
        self.registry = registry

    def _add(self, handler: EventHandler) -> None:
        if handler.event in self.registry:
            raise ValueError(f"Duplicate event registration: {handler.event}")
        if handler.digest_name is not None and any(
            existing.digest_name == handler.digest_name for existing in self.registry.values()
        ):
            raise ValueError(f"Digest {handler.digest_name!r} is assigned to multiple events")
        self.registry[handler.event] = handler

    def state_only(self, event: str, update_state: StateHandlerFn) -> None:
        self._add(EventHandler(event, update_state=update_state))

    def __call__(
        self,
        event: str,
        *,
        update_state: StateHandlerFn | None = None,
        predicate: EventPredicate | None = None,
        aggregation_group: AggregationGroup | None = None,
        digest_name: str | None = None,
        notification_disabled: bool = False,
    ) -> Callable[[NotificationFn], NotificationFn]:
        def register(func: NotificationFn) -> NotificationFn:
            self._add(
                EventHandler(
                    event,
                    notification=func,
                    update_state=update_state,
                    predicate=predicate,
                    aggregation_group=aggregation_group,
                    digest_name=digest_name,
                    notification_disabled=notification_disabled,
                )
            )
            return func

        return register

    def validate(
        self, messages: Mapping[str, MessageTemplate], descriptions: Mapping[str, str]
    ) -> None:
        # Keep templates for temporarily disabled notifications, including during rollout.
        expected = {
            name for name, handler in self.registry.items() if handler.notification is not None
        }
        for label, mapping in (("messages", messages), ("descriptions", descriptions)):
            if mismatch := expected.symmetric_difference(mapping):
                raise ValueError(f"Event {label} mismatch: {sorted(mismatch)}")


class RegisterEventMessage:
    def __init__(self, registry: dict[str, MessageTemplate], event_name: str):
        self.registry = registry
        self.event_name = event_name

    def __call__(self, func: MessageTemplate) -> MessageTemplate:
        self.registry[self.event_name] = func
        return func
