import dataclasses
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from eth_typing import ChecksumAddress
from hexbytes import HexBytes


@dataclasses.dataclass
class Block:
    number: int


@dataclasses.dataclass
class Event:
    event: str
    args: dict
    block: int
    tx: HexBytes
    address: ChecksumAddress
    log_index: int
    transaction_index: int

    def readable(self):
        args = ", ".join(f"{key}={value}" for key, value in self.args.items())
        return f"{self.event}({args})"

    @property
    def log_identity(self) -> tuple[str, str, int]:
        return (
            self.address.lower(),
            self.tx.to_0x_hex(),
            self.log_index,
        )


@dataclasses.dataclass
class EventNotification:
    source_events: tuple[Event, ...]

    def __post_init__(self) -> None:
        if not self.source_events:
            raise ValueError("EventNotification must contain at least one source event")

    @classmethod
    def from_event(cls, event: Event) -> "EventNotification":
        return cls(source_events=(event,))

    @property
    def primary_event(self) -> Event:
        return self.source_events[-1]

    @property
    def event(self) -> str:
        return self.primary_event.event

    @property
    def args(self) -> dict:
        return self.primary_event.args

    @property
    def block(self) -> int:
        return self.primary_event.block

    @property
    def tx(self) -> HexBytes:
        return self.primary_event.tx

    @property
    def address(self) -> ChecksumAddress:
        return self.primary_event.address

    def readable(self):
        args = ", ".join(f"{key}={value}" for key, value in self.args.items())
        return f"{self.event}({args})"


@dataclasses.dataclass
class EventHandler:
    """Dataclass to represent an event handler."""

    event: str
    handler: "EventHandlerFn"
    aggregation_group: "AggregationGroup | None" = None
    digest_name: str | None = None

    def __post_init__(self) -> None:
        if self.aggregation_group is not None and self.digest_name is not None:
            raise ValueError(
                f"Event {self.event!r} cannot use both aggregation and digest buffering"
            )


if TYPE_CHECKING:
    from sentinel.modules.aggregation import AggregationGroup
    from sentinel.notifications import NotificationPlan

EventHandlerFn = Callable[
    [Any, EventNotification],
    Awaitable["NotificationPlan | str | None"],
]
