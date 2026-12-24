"""One-time PTB state conversion for Alembic revision 0004."""

import asyncio
import logging
import pickle
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any

from eth_typing import ChecksumAddress
from eth_utils import to_checksum_address
from hexbytes import HexBytes
from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    field_serializer,
    field_validator,
)
from sentinel.app.chain_state import BufferedEvent
from sentinel.app.chats import move_alertmanager, normalise_node_operator_id
from sentinel.app.database import RuntimeIdentity, RuntimeIdentityMismatch
from sentinel.app.database_models import (
    AlertmanagerDeliveryRow,
    ChainStateRow,
    ChatMigrationRow,
    ChatRow,
    PendingEventRow,
    SubscriptionRow,
)
from sentinel.models import Event
from sentinel.module_types import ModuleType
from sentinel.modules.aggregation import (
    AggregationKey,
    AggregationWindow,
    TopUpAllocationAggregator,
)
from sentinel.utils import normalize_block_number
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection
from web3.datastructures import AttributeDict

logger = logging.getLogger(__name__)
Pair = tuple[int, str]


class ImportErrorDetail(ValueError):
    """Startup diagnostic without raw pickle or SQL values."""


class LegacyUnpickler(pickle.Unpickler):
    """PTB single-file format. This bot only stored simple data and Web3 values."""

    @staticmethod
    def _bytes_constructor(cls: type, name: str):
        # HexBytes on Python 3.14 is serialized via getattr(bytes, "__new__").
        if cls is bytes and name == "__new__":
            return bytes.__new__
        raise pickle.UnpicklingError("Unknown legacy constructor")

    def find_class(self, module: str, name: str) -> Any:
        allowed = {
            ("builtins", "getattr"): self._bytes_constructor,
            ("builtins", "bytes"): bytes,
            ("builtins", "dict"): dict,
            ("builtins", "set"): set,
            ("builtins", "frozenset"): frozenset,
            ("builtins", "list"): list,
            ("collections", "defaultdict"): defaultdict,
            ("hexbytes.main", "HexBytes"): HexBytes,
            ("web3.datastructures", "AttributeDict"): AttributeDict,
        }
        try:
            return allowed[module, name]
        except KeyError:
            raise pickle.UnpicklingError("Unknown legacy type") from None


class LegacyRecord(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")


class RuntimeIdentityRecord(LegacyRecord):
    schema_version: int = Field(ge=1, le=1)
    chain_id: int = Field(gt=0)
    module_address: str = Field(min_length=1)
    module_type: ModuleType

    @field_validator("module_type", mode="before")
    @classmethod
    def parse_module_type(cls, value: str) -> ModuleType:
        return ModuleType(value)


class EventRecord(LegacyRecord):
    """Legacy event payload in digests and aggregation windows."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    event: str
    args: dict[str, Any]
    block: int = Field(strict=False)
    tx: Annotated[HexBytes, BeforeValidator(HexBytes)]
    address: Annotated[ChecksumAddress, AfterValidator(to_checksum_address)]
    log_index: int = Field(strict=False)
    transaction_index: int = Field(strict=False)

    @field_serializer("tx")
    def serialize_tx(self, value: HexBytes) -> str:
        return value.to_0x_hex()

    def to_event(self) -> Event:
        return Event(**dict(self))  # Keep the parsed HexBytes value.


class AggregationKeyRecord(LegacyRecord):
    kind: str
    value: str


class AggregationWindowRecord(LegacyRecord):
    """Stored representation, distinct from the immutable aggregation window."""

    group: str
    aggregation_key: AggregationKeyRecord
    start_block: int = Field(strict=False)
    end_block: int = Field(strict=False)
    event_names: list[str]
    events: list[EventRecord]

    @property
    def window(self) -> AggregationWindow:
        return AggregationWindow(
            group=self.group,
            aggregation_key=AggregationKey(
                kind=self.aggregation_key.kind, value=self.aggregation_key.value
            ),
            start_block=self.start_block,
            end_block=self.end_block,
            events=tuple(event.to_event() for event in self.events),
        )


@dataclass
class LegacyState:
    active: dict[int, str] = field(default_factory=dict)
    previews: set[int] = field(default_factory=set)
    routed: set[Pair] = field(default_factory=set)
    listed: set[Pair] = field(default_factory=set)
    events: dict[tuple[str, str, str, int], dict[str, Any]] = field(default_factory=dict)
    skipped: Counter[str] = field(default_factory=Counter)
    block: int | None = None
    completed: int | None = None

    def add_event(self, name: str, event: Event, window: AggregationWindow | None = None) -> None:
        key = (name, *event.log_identity)
        values = BufferedEvent(event, name, window).values()
        if self.events.setdefault(key, values) != values:
            raise ImportErrorDetail("Conflicting copies of one pending log")

    def read_buffers(self, bot: dict) -> None:
        digests = bot.get("digests", {})
        if not isinstance(digests, dict):
            self.skipped["digests"] += 1
            digests = {}
        for name, records in digests.items():
            if not isinstance(records, list):
                self.skipped["digest"] += 1
                continue
            for record in records:
                try:
                    event = EventRecord.model_validate(record).to_event()
                except (TypeError, ValueError):
                    self.skipped["digest_event"] += 1
                    continue
                self.add_event(str(name), event)

        windows = bot.get("aggregation_windows", {})
        if not isinstance(windows, dict):
            self.skipped["aggregation_windows"] += 1
            return
        top_up = TopUpAllocationAggregator()
        for raw in windows.values():
            try:
                window = AggregationWindowRecord.model_validate(raw).window
            except (TypeError, ValueError):
                self.skipped["aggregation_window"] += 1
                continue
            for event in window.events:
                target = window
                if window.group in {"top_up_allocations_enabled", "top_up_allocations_disabled"}:
                    target = top_up.window_for(event)
                self.add_event(target.group, event, target)

    def chat_ids(self, values: Any) -> set[int]:
        ids = set()
        if values is None:
            return ids
        if not isinstance(values, (set, frozenset, list, tuple, dict)):
            self.skipped["chat_ids"] += 1
            return ids
        for item in values:
            try:
                ids.add(int(item))
            except (ValueError, TypeError):
                self.skipped["chat_id"] += 1
        return ids

    def read_chats(self, bot: dict, chats: dict) -> None:
        for key, kind in (
            ("user_ids", "private"),
            ("group_ids", "group"),
            ("channel_ids", "channel"),
        ):
            for chat in self.chat_ids(bot.get(key)):
                if self.active.setdefault(chat, kind) != kind:
                    raise ImportErrorDetail("Chat has multiple active membership types")
        self.previews = self.chat_ids(bot.get("dry_run_chats"))
        mapping = bot.get("no_ids_to_chats", {})
        if not isinstance(mapping, dict):
            self.skipped["routing"] += 1
            mapping = {}
        for operator, ids in mapping.items():
            self.routed.update(
                (chat, normalise_node_operator_id(operator)) for chat in self.chat_ids(ids)
            )
        for chat, data in chats.items():
            ids = data.get("node_operators") if isinstance(data, dict) else None
            if ids is None:
                continue
            if not isinstance(ids, (set, frozenset, list, tuple, dict)):
                self.skipped["node_operators"] += 1
                continue
            try:
                chat_id = int(chat)
            except (TypeError, ValueError, OverflowError):
                raise ImportErrorDetail("Invalid legacy chat ID") from None
            self.listed.update(
                (chat_id, normalise_node_operator_id(op)) for op in ids if op is not None
            )


def read_legacy(path: Path, identity: RuntimeIdentity) -> LegacyState:
    try:
        stream = path.open("rb")
    except FileNotFoundError:
        return LegacyState()
    with stream:
        try:
            data = LegacyUnpickler(stream).load()
            bot, chats = data["bot_data"], data["chat_data"]
            if not isinstance(bot, dict) or not isinstance(chats, dict):
                raise TypeError
        except Exception:
            raise ImportErrorDetail("Cannot read legacy persistence.pkl") from None

    try:
        manifest = RuntimeIdentityRecord.model_validate(bot["runtime_identity"])
    except (KeyError, ValueError, TypeError):
        raise ImportErrorDetail(
            "Missing or malformed runtime identity in persistence.pkl"
        ) from None
    if (
        RuntimeIdentity(manifest.chain_id, manifest.module_address, manifest.module_type)
        != identity
    ):
        raise RuntimeIdentityMismatch("Pickle belongs to another runtime")
    state = LegacyState()
    # PTB state stored 0 before the first checkpoint; SQLite would replay the chain from block 1.
    if bot.get("block") not in (None, 0):
        try:
            state.block = normalize_block_number(bot["block"])
            if state.block < 0:
                raise ValueError
        except (ValueError, TypeError, OverflowError):
            raise ImportErrorDetail("Invalid legacy checkpoint") from None
    try:
        jobs = bot.get("scheduled_jobs", {})
        if "deposit_digest" in jobs:
            boundary = datetime.fromisoformat(jobs["deposit_digest"]["completed_for"])
            if boundary.tzinfo is None:
                raise ValueError
            state.completed = int(boundary.timestamp())
    except (KeyError, ValueError, TypeError):
        state.skipped["deposit_digest_boundary"] += 1
    state.read_chats(bot, chats)
    state.read_buffers(bot)
    return state


async def chat_aliases(connection: AsyncConnection) -> dict[int, int]:
    """Resolve each chain once. Move closer destinations first so their preferences win."""
    rows = await connection.execute(
        select(ChatMigrationRow.old_chat_id, ChatMigrationRow.new_chat_id)
    )
    redirects = {old: new for old, new in rows}
    aliases: dict[int, int] = {}
    for chat in redirects:
        path: dict[int, int] = {}
        while chat in redirects and chat not in aliases:
            if chat in path:
                raise ImportErrorDetail("Cyclic chat migration")
            path[chat] = redirects[chat]
            chat = redirects[chat]
        aliases.update(dict.fromkeys(reversed(path), aliases.get(chat, chat)))
    return aliases


async def migrate(connection: AsyncConnection, identity: RuntimeIdentity) -> None:
    """Alembic owns the transaction. Only 0004 looks for a sibling PTB file."""
    database = connection.engine.url.database
    if not database:
        raise ImportErrorDetail("Expected the Sentinel database path")
    path = Path(database).with_name("persistence.pkl")
    state = await asyncio.to_thread(read_legacy, path, identity)
    await populate(connection, state)


async def populate(connection: AsyncConnection, state: LegacyState) -> None:
    aliases = await chat_aliases(connection)

    def canonical(pairs: set[Pair]) -> set[Pair]:
        return {(aliases.get(chat, chat), op) for chat, op in pairs}

    pairs = canonical(state.listed)
    conflicts = pairs ^ canonical(state.routed)
    if conflicts:
        raise ImportErrorDetail(
            f"Legacy subscription indexes disagree on {len(conflicts)} chat/operator pairs. "
            "Reconcile persistence.pkl before restarting Sentinel"
        )
    active = {aliases.get(chat, chat): kind for chat, kind in state.active.items()}
    previews = {aliases.get(chat, chat) for chat in state.previews}

    deliveries = select(AlertmanagerDeliveryRow.id, AlertmanagerDeliveryRow.chat_id).order_by(
        AlertmanagerDeliveryRow.id
    )
    queue = [
        (row_id, aliases.get(chat, chat)) for row_id, chat in await connection.execute(deliveries)
    ]
    for old, target in aliases.items():
        await move_alertmanager(connection, old, target)

    chat_ids = set(active) | previews | {chat for chat, _ in pairs}
    if chat_ids:
        await connection.execute(
            insert(ChatRow),
            [
                dict(
                    chat_id=chat,
                    kind=active.get(chat),
                    active=chat in active,
                    dry_run_enabled=chat in previews,
                )
                for chat in sorted(chat_ids)
            ],
        )
    if pairs:
        await connection.execute(
            insert(SubscriptionRow),
            [dict(chat_id=chat, operator_id=op) for chat, op in sorted(pairs)],
        )
    if state.events:
        await connection.execute(insert(PendingEventRow), list(state.events.values()))
    await connection.execute(
        update(ChainStateRow).values(block=state.block, digest_completed_at=state.completed)
    )

    # Verify routing, pending logs and FIFO order before Alembic records the revision.
    stored_pairs = select(SubscriptionRow.chat_id, SubscriptionRow.operator_id)
    active_pairs = stored_pairs.join(ChatRow).where(ChatRow.active)
    pending = select(
        PendingEventRow.buffer,
        PendingEventRow.address,
        PendingEventRow.tx,
        PendingEventRow.log_index,
    )
    logs = {
        (name, address, HexBytes(tx).to_0x_hex(), index)
        for name, address, tx, index in await connection.execute(pending)
    }
    if (
        set(await connection.execute(stored_pairs)) != pairs
        or set(await connection.execute(active_pairs))
        != {(c, op) for c, op in pairs if c in active}
        or logs != set(state.events)
        or list(await connection.execute(deliveries)) != queue
        or (
            await connection.execute(select(ChainStateRow.block, ChainStateRow.digest_completed_at))
        ).one()
        != (state.block, state.completed)
    ):
        raise ImportErrorDetail("Reconciliation failed. All writes rolled back")
    if state.skipped:
        logger.warning("Skipped malformed legacy records in revision 0004: %s", dict(state.skipped))
    logger.info(
        "Revision 0004 prepared %d chats, %d subscriptions, %d pending events and %d deliveries at block %s",
        len(chat_ids),
        len(pairs),
        len(logs),
        len(queue),
        state.block,
    )
