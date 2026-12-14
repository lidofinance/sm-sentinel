"""SQLite checkpoints and pending chain logs. Network calls run outside transactions."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from itertools import groupby
from typing import Any

from eth_utils import to_checksum_address
from hexbytes import HexBytes
from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from sentinel.app.database import SQL_CHUNK, SentinelDatabase
from sentinel.app.database_models import ChainStateRow as Progress
from sentinel.app.database_models import PendingEventRow as Pending
from sentinel.models import Event
from sentinel.modules.aggregation import AggregationKey, AggregationWindow

_WINDOW = (
    Pending.window_end,
    Pending.window_start,
    Pending.buffer,
    Pending.key_kind,
    Pending.key_value,
)
_ORDER = (Pending.block, Pending.transaction_index, Pending.log_index)


def _encode(value: Any) -> Any:
    """Tag every sequence so ABI arrays cannot be mistaken for byte strings."""
    if isinstance(value, HexBytes):
        return ["hexbytes", value.hex()]
    if isinstance(value, bytes):
        return ["bytes", value.hex()]
    if isinstance(value, (tuple, list)):
        return ["tuple" if isinstance(value, tuple) else "list", [_encode(v) for v in value]]
    if isinstance(value, Mapping):
        return {k: _encode(v) for k, v in value.items()}
    return value  # Python's JSON codec preserves arbitrary precision integers.


def _decode(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _decode(v) for k, v in value.items()}
    if isinstance(value, list):
        kind, payload = value
        if kind in ("bytes", "hexbytes"):
            raw = bytes.fromhex(payload)
            return HexBytes(raw) if kind == "hexbytes" else raw
        return {"tuple": tuple, "list": list}[kind](_decode(v) for v in payload)
    return value


@dataclass(frozen=True, slots=True)
class BufferedEvent:
    event: Event
    buffer: str
    window: AggregationWindow | None = None

    def values(self) -> dict[str, Any]:
        event = self.event
        window = self.window
        return dict(
            buffer=self.buffer,
            event=event.event,
            args=_encode(event.args),
            block=event.block,
            address=event.address.lower(),
            tx=bytes(event.tx),
            transaction_index=event.transaction_index,
            log_index=event.log_index,
            key_kind=window.aggregation_key.kind if window else None,
            key_value=window.aggregation_key.value if window else None,
            window_start=window.start_block if window else None,
            window_end=window.end_block if window else None,
        )


def _event(row: Pending) -> Event:
    return Event(
        row.event,
        _decode(row.args),
        row.block,
        HexBytes(row.tx),
        to_checksum_address(row.address),
        row.log_index,
        row.transaction_index,
    )


async def _discard(session: AsyncSession, ids: Sequence[int]) -> None:
    for start in range(0, len(ids), SQL_CHUNK):
        await session.execute(delete(Pending).where(Pending.id.in_(ids[start : start + SQL_CHUNK])))


async def _window_count(session: AsyncSession) -> int:
    windows = select(*_WINDOW).where(Pending.window_end.is_not(None)).distinct()
    return (
        await session.execute(select(func.count()).select_from(windows.subquery()))
    ).scalar_one()


async def _anchor_windows(
    session: AsyncSession, rows: list[dict[str, Any]], windows: list[AggregationWindow]
) -> None:
    """The first event for a key anchors its bounds, even across replay batches."""
    overlaps = (
        select(*_WINDOW)
        .where(
            Pending.window_end >= min(w.start_block for w in windows),
            Pending.window_start <= max(w.start_block for w in windows),
            Pending.window_start < Pending.window_end,
        )
        .distinct()
    )
    ranges: dict[tuple[str, str, str], list[tuple[int, int]]] = {}
    for end, start, group, kind, value in await session.execute(overlaps):
        ranges.setdefault((group, kind, value), []).append((start, end))
    for row in rows:
        if row["window_start"] == row["window_end"]:
            continue
        key = (row["buffer"], row["key_kind"], row["key_value"])
        bounds = ranges.setdefault(key, [])
        for start, end in bounds:
            if start <= row["block"] <= end:
                row.update(window_start=start, window_end=end)
                break
        else:
            bounds.append((row["window_start"], row["window_end"]))


@dataclass(slots=True)
class ChainState:
    database: SentinelDatabase
    # Synchronous Prometheus reads. Only publish values after the transaction commits.
    processed_block: int | None = field(init=False, default=None)
    pending_windows: int = field(init=False, default=0)

    async def load(self) -> None:
        async with self.database.session() as session:
            self.processed_block = (await session.execute(select(Progress.block))).scalar_one()
            self.pending_windows = await _window_count(session)

    async def append(self, batch: Sequence[BufferedEvent]) -> None:
        """One short write for a replay batch or a single live log."""
        if not batch:
            return
        rows = [item.values() for item in batch]
        windows = [item.window for item in batch if item.window is not None]
        async with self.database.transaction() as session:
            if any(w.start_block != w.end_block for w in windows):
                await _anchor_windows(session, rows, windows)
            # Keep mixed digest and window rows in one executemany operation.
            await session.execute(
                insert(Pending).on_conflict_do_nothing().execution_options(render_nulls=True), rows
            )
            count = await _window_count(session) if windows else None
        if count is not None:
            self.pending_windows = count

    async def ready_windows(self, block: int) -> list[tuple[AggregationWindow, list[int]]]:
        query = select(Pending).where(Pending.window_end <= block).order_by(*_WINDOW, *_ORDER)
        async with self.database.session() as session:
            rows = (await session.scalars(query)).all()
        windows = []
        for (end, start, group, kind, value), logs in groupby(
            rows, lambda r: (r.window_end, r.window_start, r.buffer, r.key_kind, r.key_value)
        ):
            records = list(logs)
            window = AggregationWindow(
                group,
                AggregationKey(kind, value),
                start,
                end,
                tuple(map(_event, records)),
            )
            windows.append((window, [r.id for r in records]))
        return windows

    async def checkpoint(
        self, block: int, consumed: Sequence[int] = (), *, initial: bool = False
    ) -> None:
        """Only acknowledge the exact inputs handed off by this range."""
        async with self.database.transaction() as session:
            await _discard(session, consumed)
            value = block if initial else func.max(func.coalesce(Progress.block, 0), block)
            committed = await session.scalar(
                update(Progress).values(block=value).returning(Progress.block)
            )
            count = await _window_count(session) if consumed else None
        self.processed_block = committed
        if count is not None:
            self.pending_windows = count

    async def digest(self, name: str, through: int) -> tuple[tuple[Event, ...], list[int]]:
        async with self.database.session() as session:
            rows = (
                await session.scalars(
                    select(Pending)
                    .where(
                        Pending.buffer == name,
                        Pending.window_end.is_(None),
                        Pending.block <= through,
                    )
                    .order_by(*_ORDER)
                )
            ).all()
        return tuple(map(_event, rows)), [row.id for row in rows]

    async def digest_due(self, name: str, due: datetime) -> bool:
        async with self.database.transaction() as session:
            completed = await session.scalar(select(Progress.digest_completed_at))
            if completed is not None:
                return completed < due.timestamp()
            if await session.scalar(select(Pending.id).where(Pending.buffer == name).limit(1)):
                return True
            # A fresh install has no earlier digest to make up.
            await session.execute(update(Progress).values(digest_completed_at=int(due.timestamp())))
            return False

    async def complete_digest(self, ids: Sequence[int], due: datetime | None) -> None:
        async with self.database.transaction() as session:
            await _discard(session, ids)
            if due is not None:
                await session.execute(
                    update(Progress).values(digest_completed_at=int(due.timestamp()))
                )
