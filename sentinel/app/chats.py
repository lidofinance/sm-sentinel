"""One subscription row serves both Telegram menus and notification routing."""

from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy import delete, func, literal, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from sentinel.app.database import SQL_CHUNK, SentinelDatabase
from sentinel.app.database_models import (
    AlertmanagerDeliveryRow,
    AlertmanagerPreferenceRow,
    ChatMigrationRow,
    ChatRow,
    SubscriptionRow,
)


def normalise_node_operator_id(value: object) -> str:
    """Canonical decimal text also handles operator IDs beyond SQLite's integer range."""
    key = str(value)
    if not key.isdecimal():
        return key
    if not key.isascii():
        key = "".join(str(int(digit)) for digit in key)
    return key.lstrip("0") or "0"


class ChatMigrationConflict(ValueError):
    """The recorded migration cannot be reconciled with this destination."""


async def _current_chat(session: AsyncSession, chat_id: int) -> int:
    seen: set[int] = set()
    while chat_id not in seen:
        seen.add(chat_id)
        target = await session.scalar(
            select(ChatMigrationRow.new_chat_id).where(ChatMigrationRow.old_chat_id == chat_id)
        )
        if target is None:
            return chat_id
        chat_id = target
    raise ChatMigrationConflict("Cyclic chat migration")


async def move_alertmanager(session: AsyncSession | AsyncConnection, old: int, target: int) -> None:
    prefs = AlertmanagerPreferenceRow
    await session.execute(
        insert(prefs)
        .from_select(
            ["chat_id", "source_id", "enabled"],
            select(literal(target), prefs.source_id, prefs.enabled).where(prefs.chat_id == old),
        )
        .on_conflict_do_nothing()
    )
    await session.execute(delete(prefs).where(prefs.chat_id == old))
    await session.execute(
        update(AlertmanagerDeliveryRow)
        .where(AlertmanagerDeliveryRow.chat_id == old)
        .values(chat_id=target)
    )


async def subscribers_by_operator(
    session: AsyncSession,
    operators: Iterable[str],
) -> dict[str, set[int]]:
    ids = list({normalise_node_operator_id(op) for op in operators})
    result: dict[str, set[int]] = {}
    for start in range(0, len(ids), SQL_CHUNK):
        pairs = await session.execute(
            select(SubscriptionRow.operator_id, SubscriptionRow.chat_id)
            .join(ChatRow)
            .where(ChatRow.active, SubscriptionRow.operator_id.in_(ids[start : start + SQL_CHUNK]))
        )
        for operator, chat_id in pairs:
            result.setdefault(operator, set()).add(chat_id)
    return result


async def preview_chats(session: AsyncSession) -> set[int]:
    # Preview-only chats have no ordinary membership. Respect explicit departures.
    eligible = ChatRow.kind.is_(None) | ((ChatRow.kind == "private") & ChatRow.active)
    query = select(ChatRow.chat_id).where(ChatRow.dry_run_enabled, eligible)
    return set(await session.scalars(query))


async def _following(session: AsyncSession, chat_id: int) -> set[str]:
    query = select(SubscriptionRow.operator_id).where(SubscriptionRow.chat_id == chat_id)
    return set(await session.scalars(query))


async def _membership(session: AsyncSession, chat_id: int, kind: str, active: bool) -> None:
    values = {"kind": "group" if kind == "supergroup" else kind, "active": active}
    await session.execute(
        insert(ChatRow)
        .values(chat_id=chat_id, **values)
        .on_conflict_do_update(index_elements=[ChatRow.chat_id], set_=values)
    )


@dataclass
class AlertmanagerPreferences:
    """Explicit source settings keyed by Telegram chat and authenticated source."""

    _session: AsyncSession

    async def for_chat(self, chat_id: int) -> dict[str, bool]:
        chat_id = await _current_chat(self._session, chat_id)
        rows = await self._session.execute(
            select(AlertmanagerPreferenceRow.source_id, AlertmanagerPreferenceRow.enabled).where(
                AlertmanagerPreferenceRow.chat_id == chat_id
            )
        )
        return {source: enabled for source, enabled in rows}

    async def for_source(self, source_id: str) -> dict[int, bool]:
        rows = await self._session.execute(
            select(AlertmanagerPreferenceRow.chat_id, AlertmanagerPreferenceRow.enabled).where(
                AlertmanagerPreferenceRow.source_id == source_id
            )
        )
        return {chat: enabled for chat, enabled in rows}

    async def set_enabled(
        self, chat_id: int, source_id: str, *, enabled: bool, default_enabled: bool
    ) -> int | None:
        """Return the current chat ID to notify when the effective choice changes."""
        chat_id = await _current_chat(self._session, chat_id)
        row = await self._session.get(AlertmanagerPreferenceRow, (chat_id, source_id))
        previous = default_enabled if row is None else row.enabled
        if row is None:
            self._session.add(
                AlertmanagerPreferenceRow(chat_id=chat_id, source_id=source_id, enabled=enabled)
            )
        else:
            row.enabled = enabled
        return chat_id if previous != enabled else None


@dataclass(frozen=True, slots=True)
class Subscriptions:
    _database: SentinelDatabase

    async def migrate_chat(self, old: int, new: int) -> int:
        """Keep redirects for late callbacks. Move all state together, preserving FIFO IDs."""
        async with self._database.transaction() as session:
            target = await _current_chat(session, new)
            source = await _current_chat(session, old)
            if source == target and (old == new or source != old):
                return target
            if source != old or target == old:
                raise ChatMigrationConflict("Conflicting chat migration")
            session.add(ChatMigrationRow(old_chat_id=old, new_chat_id=new))
            chat = await session.get(ChatRow, old)
            if chat is not None:
                await session.execute(
                    insert(ChatRow)
                    .values(chat_id=target, kind="group", active=chat.active)
                    # A row without a kind has unknown membership (revision 0004 imports it as
                    # inactive), so the old chat decides. A known departure stays inactive.
                    .on_conflict_do_update(
                        index_elements=[ChatRow.chat_id],
                        set_={"kind": "group", "active": chat.active},
                        where=ChatRow.kind.is_(None),
                    )
                )
                await session.execute(
                    insert(SubscriptionRow)
                    .from_select(
                        ["chat_id", "operator_id"],
                        select(literal(target), SubscriptionRow.operator_id).where(
                            SubscriptionRow.chat_id == old
                        ),
                    )
                    .on_conflict_do_nothing()
                )
                await session.execute(delete(SubscriptionRow).where(SubscriptionRow.chat_id == old))
                await session.delete(chat)
            await move_alertmanager(session, old, target)
            return target

    async def membership(self, chat_id: int, kind: str, active: bool) -> None:
        async with self._database.transaction() as session:
            # A late departure from a retired group says nothing about its successor.
            if await _current_chat(session, chat_id) == chat_id:
                await _membership(session, chat_id, kind, active)

    async def follow(self, chat_id: int, kind: str, operators: Iterable[str]) -> None:
        ids = {normalise_node_operator_id(op) for op in operators}
        if not ids:
            return
        async with self._database.transaction() as session:
            target = await _current_chat(session, chat_id)
            # A callback waiting on RPC can finish after the upgraded group has left.
            if target == chat_id or await session.get(ChatRow, target) is None:
                await _membership(session, target, kind, True)
            await session.execute(
                insert(SubscriptionRow).on_conflict_do_nothing(),
                [{"chat_id": target, "operator_id": op} for op in ids],
            )

    async def unfollow(self, chat_id: int, operators: Iterable[str]) -> list[str]:
        """Return missing IDs without removing any part of an invalid selection."""
        ids = list(dict.fromkeys(normalise_node_operator_id(op) for op in operators))
        async with self._database.transaction() as session:
            chat_id = await _current_chat(session, chat_id)
            current = await _following(session, chat_id)
            missing = [op for op in ids if not op.isdecimal() or op not in current]
            if not missing:
                for start in range(0, len(ids), SQL_CHUNK):
                    await session.execute(
                        delete(SubscriptionRow).where(
                            SubscriptionRow.chat_id == chat_id,
                            SubscriptionRow.operator_id.in_(ids[start : start + SQL_CHUNK]),
                        )
                    )
            return missing

    async def following(self, chat_id: int) -> set[str]:
        async with self._database.session() as session:
            return await _following(session, await _current_chat(session, chat_id))

    async def active_chats(self) -> set[int]:
        async with self._database.session() as session:
            return set(await session.scalars(select(ChatRow.chat_id).where(ChatRow.active)))

    async def by_operator(self, operators: Iterable[str]) -> dict[str, set[int]]:
        async with self._database.session() as session:
            return await subscribers_by_operator(session, operators)

    async def targets(self, operators: Iterable[str] | None = None) -> set[int]:
        if operators is not None:
            recipients = await self.by_operator(operators)
            return {chat for chats in recipients.values() for chat in chats}
        query = select(SubscriptionRow.chat_id).join(ChatRow).where(ChatRow.active).distinct()
        async with self._database.session() as session:
            return set(await session.scalars(query))

    async def source_settings(self, chat_id: int, sources: Iterable[str]) -> dict[str, bool]:
        default = self._database.identity.module_type.alertmanager_enabled_by_default
        async with self._database.session() as session:
            preferences = await AlertmanagerPreferences(session).for_chat(chat_id)
        return {source: preferences.get(source, default) for source in sources}

    async def set_source_enabled(
        self, chat_id: int, source_id: str, *, enabled: bool
    ) -> int | None:
        async with self._database.transaction() as session:
            return await AlertmanagerPreferences(session).set_enabled(
                chat_id,
                source_id,
                enabled=enabled,
                default_enabled=self._database.identity.module_type.alertmanager_enabled_by_default,
            )

    async def preview_chats(self) -> set[int]:
        async with self._database.session() as session:
            return await preview_chats(session)

    async def counts(self) -> tuple[int, dict[str, dict[str, int]]]:
        async with self._database.session() as session:
            rows = await session.execute(
                select(SubscriptionRow.operator_id, ChatRow.kind, func.count())
                .join(ChatRow)
                .where(ChatRow.active)
                .group_by(SubscriptionRow.operator_id, ChatRow.kind)
            )
            stats: dict[str, dict[str, int]] = {}
            for operator, kind, count in rows:
                counts = stats.setdefault(
                    operator, {"private": 0, "group": 0, "channel": 0, "total": 0}
                )
                counts[kind] += count
                counts["total"] += count
            total = await session.scalar(
                select(func.count(SubscriptionRow.chat_id.distinct()))
                .join(ChatRow)
                .where(ChatRow.active)
            )
            return total or 0, stats

    async def preview_setting(self, admin_id: int, enabled: bool | None = None) -> bool:
        if enabled is None:
            async with self._database.session() as session:
                return bool(
                    await session.scalar(
                        select(ChatRow.dry_run_enabled).where(ChatRow.chat_id == admin_id)
                    )
                )
        async with self._database.transaction() as session:
            await session.execute(
                insert(ChatRow)
                .values(chat_id=admin_id, kind=None, active=False, dry_run_enabled=enabled)
                .on_conflict_do_update(
                    index_elements=[ChatRow.chat_id], set_={"dry_run_enabled": enabled}
                )
            )
        return enabled
