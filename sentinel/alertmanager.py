"""Alertmanager's webhook format with Sentinel's fixed operator routing labels."""

import re
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from enum import StrEnum
from functools import partial
from typing import Annotated, Literal, TypeAlias

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, ValidationError, field_validator

from sentinel.config import ExplorerLinks
from sentinel.modules.formatting import Bold, Text, TextLink, markdown, nl, node_operator_line

MAX_ALERTS_PER_REQUEST = 1000
TELEGRAM_MESSAGE_UNITS = 4000

# Plain text with the MarkdownV2 node that renders it.
StyledText: TypeAlias = tuple[Callable[[str], Text], str]


class InvalidAlertmanagerWebhook(ValueError):
    """The entire webhook must be rejected before any notifications are queued."""


class AlertStatus(StrEnum):
    FIRING = "firing"
    RESOLVED = "resolved"


ALERT_STATUS_ICONS = {AlertStatus.FIRING: "🚨", AlertStatus.RESOLVED: "ℹ️"}


def _decimal_label(value: object) -> int:
    if (
        not isinstance(value, str)
        or not value.isascii()
        or not value.isdecimal()
        or len(value) > 78
    ):
        raise ValueError("Expected a decimal integer string")
    return int(value)


UInt256Label = Annotated[
    int,
    BeforeValidator(_decimal_label, json_schema_input_type=str),
    Field(ge=0, lt=2**256),
]


class AlertmanagerLabels(BaseModel):
    """Required routing labels; additional Alertmanager labels remain strings."""

    model_config = ConfigDict(strict=True, extra="allow")
    __pydantic_extra__: dict[str, str] = Field(init=False)

    chain_id: Annotated[UInt256Label, Field(ge=1)]
    staking_module_id: Annotated[UInt256Label, Field(ge=1)]
    node_operator_id: UInt256Label
    alertname: str

    @field_validator("alertname")
    @classmethod
    def nonblank_name(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("alertname is required")
        return value


class AlertmanagerAlert(BaseModel):
    """The per-alert wire fields consumed by Sentinel."""

    model_config = ConfigDict(strict=True, extra="ignore")

    status: AlertStatus
    labels: AlertmanagerLabels
    annotations: dict[str, str] = Field(default_factory=dict)

    @field_validator("status", mode="before")
    @classmethod
    def parse_status(cls, value: object) -> AlertStatus:
        if isinstance(value, str):
            try:
                return AlertStatus(value)
            except ValueError:
                pass
        raise ValueError("status must be firing or resolved")


class AlertmanagerWebhook(BaseModel):
    """Validate the supported v4 subset without requiring unused protocol fields."""

    model_config = ConfigDict(strict=True, extra="ignore")

    version: Literal["4"]
    truncated_alerts: int = Field(default=0, alias="truncatedAlerts")
    alerts: list[AlertmanagerAlert] = Field(min_length=1, max_length=MAX_ALERTS_PER_REQUEST)

    @field_validator("truncated_alerts", mode="before")
    @classmethod
    def complete_batch(cls, value: object) -> int:
        if type(value) is not int or value != 0:
            raise ValueError("Truncated alert batches are not supported; use max_alerts: 0")
        return 0


def _reference_number(value: str) -> int | None:
    if re.fullmatch(r"[0-9]{1,20}", value):
        number = int(value)
        if number < 2**64:
            return number
    return None


def _reference_hex(value: str, digits: int) -> str | None:
    value = value.removeprefix("0x")
    if len(value) == digits and re.fullmatch(r"[0-9a-fA-F]+", value):
        return f"0x{value}"
    return None


def _short_hex(value: str) -> str:
    return f"{value[:10]}…{value[-6:]}"


@dataclass(frozen=True, slots=True)
class AlertReferences:
    epoch: int | None = None
    slot: int | None = None
    validator_index: int | None = None
    validator_pubkey: str | None = None
    block_number: int | None = None
    tx_hash: str | None = None
    address: str | None = None

    @classmethod
    def from_annotations(cls, annotations: dict[str, str]) -> "AlertReferences":
        epoch = _reference_number(annotations.get("epoch", ""))
        if epoch is None:
            # Ethereum Validators Monitoring also publishes this Discord footer annotation.
            footer = re.fullmatch(r"Epoch • ([0-9]{1,20})", annotations.get("footer_text", ""))
            if footer:
                epoch = _reference_number(footer[1])
        return cls(
            epoch=epoch,
            slot=_reference_number(annotations.get("slot", "")),
            validator_index=_reference_number(annotations.get("validator_index", "")),
            validator_pubkey=_reference_hex(annotations.get("validator_pubkey", ""), 96),
            block_number=_reference_number(annotations.get("block_number", "")),
            tx_hash=_reference_hex(annotations.get("tx_hash", ""), 64),
            address=_reference_hex(annotations.get("address", ""), 40),
        )

    def links(self, explorers: ExplorerLinks) -> Iterator[tuple[str, str]]:
        if explorers.beaconchain_url:
            if self.epoch is not None:
                yield f"Epoch {self.epoch}", explorers.epoch(self.epoch)
            if self.slot is not None:
                yield f"Slot {self.slot}", explorers.slot(self.slot)
            if self.validator_index is not None:
                yield f"Validator {self.validator_index}", explorers.validator(self.validator_index)
            elif self.validator_pubkey:
                yield (
                    f"Validator {_short_hex(self.validator_pubkey)}",
                    explorers.validator(self.validator_pubkey),
                )
        if explorers.etherscan_url:
            if self.block_number is not None:
                yield f"Block {self.block_number}", explorers.block(self.block_number)
            if self.tx_hash:
                yield f"Transaction {_short_hex(self.tx_hash)}", explorers.transaction(self.tx_hash)
            if self.address:
                yield f"Address {_short_hex(self.address)}", explorers.address(self.address)


@dataclass(frozen=True, slots=True)
class OperatorAlert:
    chain_id: int
    staking_module_id: int
    node_operator_id: str
    name: str
    status: AlertStatus
    title: str
    description: str
    references: AlertReferences = AlertReferences()

    @property
    def heading(self) -> str:
        """The `title` annotation, or `alertname` when the source does not provide one."""
        return self.title if self.title.strip() else self.name

    def messages(
        self,
        *,
        source_id: str,
        node_operator_name: str | None = None,
        explorers: ExplorerLinks = ExplorerLinks(None, None),
    ) -> tuple[str, ...]:
        """Render MarkdownV2 messages in the bot's notification style.

        Labels and annotations are escaped, so their markup is shown literally.
        """
        parts: list[StyledText] = [
            (Text, f"{ALERT_STATUS_ICONS[self.status]} "),
            (Bold, self.heading),
        ]
        if self.status is AlertStatus.RESOLVED:
            # The source's status, not proof that the operator recovered.
            parts.append((Text, " (resolved)"))
        if self.description:
            parts.append((Text, nl() + self.description))
        operator_line = node_operator_line(self.node_operator_id, node_operator_name)
        parts.append((Text, f"{nl()}{operator_line}"))
        for label, url in self.references.links(explorers):
            parts.extend(((Text, nl(1)), (partial(TextLink, url=url), label)))
        parts.append((Text, f"{nl(1)}Source: {source_id}"))
        return split_telegram_markdown(parts)


def parse_alertmanager_webhook(payload: object) -> tuple[OperatorAlert, ...]:
    try:
        webhook = AlertmanagerWebhook.model_validate(payload)
    except ValidationError as exc:
        # HTTP errors identify the field without reflecting raw labels or annotations.
        error = exc.errors(include_input=False, include_context=False, include_url=False)[0]
        location = ".".join(str(part) for part in error["loc"]) or "webhook"
        raise InvalidAlertmanagerWebhook(f"{location}: {error['msg']}") from exc

    result: list[OperatorAlert] = []
    for alert in webhook.alerts:
        labels = alert.labels
        result.append(
            OperatorAlert(
                chain_id=labels.chain_id,
                staking_module_id=labels.staking_module_id,
                node_operator_id=str(labels.node_operator_id),
                name=labels.alertname,
                status=alert.status,
                title=alert.annotations.get("title", ""),
                description=alert.annotations.get("description", ""),
                references=AlertReferences.from_annotations(alert.annotations),
            )
        )
    return tuple(result)


def split_telegram_markdown(parts: Sequence[StyledText]) -> tuple[str, ...]:
    """Split styled text by Telegram's UTF-16 length limit, then render each chunk as MarkdownV2.

    Telegram counts the limit after entity parsing, so splitting happens before escaping and
    never cuts an escape sequence or entity in half.
    """
    chunks: list[list[Text]] = [[]]
    units = 0
    for style, text in parts:
        start = 0
        for index, char in enumerate(text):
            char_units = 2 if ord(char) > 0xFFFF else 1
            if units + char_units > TELEGRAM_MESSAGE_UNITS:
                if index > start:
                    chunks[-1].append(style(text[start:index]))
                chunks.append([])
                start = index
                units = 0
            units += char_units
        if start < len(text):
            chunks[-1].append(style(text[start:]))
    return tuple(markdown(*chunk) for chunk in chunks if chunk)
