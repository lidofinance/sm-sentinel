"""One-time startup migration using disposable PTB and SQLite installations."""

import copy
import pickle
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from alembic import command
from alembic.config import Config
from hexbytes import HexBytes
from pydantic import ValidationError
from sentinel.app.alertmanager_storage import AlertmanagerOutbox
from sentinel.app.chain_state import ChainState
from sentinel.app.chats import AlertmanagerPreferences, Subscriptions
from sentinel.app.database import MIGRATIONS_PATH, RuntimeIdentity, RuntimeIdentityMismatch
from sentinel.app.database_models import ChainStateRow, ChatMigrationRow, ChatRow, PendingEventRow
from sentinel.migrations import legacy_0004 as importer
from sentinel.migrations.legacy_0004 import EventRecord, ImportErrorDetail, RuntimeIdentityRecord
from sentinel.module_types import ModuleType
from sentinel.modules.aggregation import TopUpAllocationAggregator
from sentinel.services.digest import DigestGroups
from sqlalchemy import select
from telegram.ext import ExtBot, PicklePersistence

IDENTITY = RuntimeIdentity(1, "0x1234", ModuleType.COMMUNITY)
MANIFEST = dict(
    schema_version=1, chain_id=1, module_type=ModuleType.COMMUNITY.value, module_address="0x1234"
)
DIGEST = DigestGroups.DEPOSITED_SIGNING_KEYS


@pytest.fixture
def stored_event():
    return dict(
        event="Example",
        args={"amount": 2**256 - 1, "nested": {"proof": HexBytes("0xff00")}},
        block=123,
        tx="0x" + "ab" * 32,
        address="0x" + "12" * 20,
        log_index=2,
        transaction_index=1,
    )


def test_event_record_preserves_binary_arguments_and_uint256(stored_event):
    record = copy.deepcopy(stored_event)
    restored = EventRecord.model_validate(record)
    assert restored.model_dump() == stored_event
    assert isinstance(restored.to_event().tx, HexBytes)
    assert isinstance(restored.to_event().args["nested"]["proof"], HexBytes)
    for name in ("block", "log_index", "transaction_index"):
        record[name] = str(record[name])
    record["future_field"] = {"ignored": True}
    assert EventRecord.model_validate(record) == restored


@pytest.mark.parametrize(
    "field,value", [("event", None), ("args", []), ("block", 1.5), ("address", "bad-address")]
)
def test_event_record_rejects_malformed_fields(stored_event, field, value):
    with pytest.raises(ValidationError):
        EventRecord.model_validate({**stored_event, field: value})


@pytest.mark.parametrize(
    "field,value",
    [
        ("schema_version", True),
        ("schema_version", 2),
        ("chain_id", True),
        ("chain_id", "1"),
        ("module_type", "unknown"),
        ("module_address", ""),
    ],
)
def test_runtime_identity_record_remains_strict(field, value):
    with pytest.raises(ValidationError):
        RuntimeIdentityRecord.model_validate({**MANIFEST, field: value})


def save_pickle(path, bot, chats=None):
    data = {"bot_data": bot, "chat_data": chats or {}, "user_data": {}, "conversations": {}}
    (path / "persistence.pkl").write_bytes(pickle.dumps(data))


def window(group, events):
    return dict(
        group=group,
        aggregation_key={"kind": "global", "value": "all"},
        start_block="123",
        end_block=123,
        event_names=[event["event"] for event in events],
        events=events,
    )


async def test_startup_migrates_ptb_routes_windows_digest_and_opt_ins_once(
    database_factory, tmp_path, stored_event, caplog, monkeypatch
):
    legacy = tmp_path / "persistence.pkl"
    persistence = PicklePersistence(filepath=legacy, on_flush=True)
    persistence.set_bot(ExtBot("123:TEST"))
    enabled = {**stored_event, "event": "TopUpAllocationEnabled", "log_index": 3}
    disabled = {**stored_event, "event": "TopUpAllocationDisabled", "log_index": 4}
    future = {**enabled, "block": 124, "log_index": 5}
    await persistence.update_bot_data(
        {
            "runtime_identity": MANIFEST,
            "block": "123",
            "user_ids": {10, "11"},
            "dry_run_chats": {10},
            "group_ids": {-10},
            "no_ids_to_chats": {"005": {10}, 5: {-10}, "٠٥": {77}, "legacy": {11}},
            "aggregation_windows": {
                "legacy-a": window("top_up_allocations_enabled", [enabled, future]),
                "legacy-b": window("top_up_allocations_disabled", [disabled]),
                "current": window("top_up_allocation_changes", [enabled]),
                "bad": {"group": "corrupt"},
            },
            "digests": {DIGEST: [stored_event, stored_event, {"bad": "ignored"}]},
            "scheduled_jobs": {"deposit_digest": {"completed_for": "2026-03-01T10:00:00+05:00"}},
            "admin_ids": {777},
        }
    )
    for chat, ops in [(10, [5]), (-10, {"05"}), (77, {"5"}), (11, {"legacy"})]:
        await persistence.update_chat_data(chat, {"node_operators": ops})
    await persistence.update_user_data(10, {"broadcast_preview_message_id": 9999})
    await persistence.flush()
    original = legacy.read_bytes()
    db = await database_factory()
    assert "aggregation_window" in caplog.text and "digest_event" in caplog.text
    assert legacy.read_bytes() == original
    subscriptions = Subscriptions(db)
    assert await subscriptions.targets(["5"]) == {10, -10}
    assert await subscriptions.following(77) == {"5"}
    assert await subscriptions.following(11) == {"legacy"}
    assert await subscriptions.preview_setting(10)
    async with db.session() as session:
        assert (await session.get_one(ChatRow, 77)).kind is None
        progress = await session.get_one(ChainStateRow, 1)
        assert progress.digest_completed_at == datetime(2026, 3, 1, 5, tzinfo=UTC).timestamp()
    state = ChainState(db)
    await state.load()
    assert (state.processed_block, state.pending_windows) == (123, 2)
    assert (await state.digest(DIGEST, 123))[0] == (
        EventRecord.model_validate(stored_event).to_event(),
    )
    (ready, _), (next_window, _) = await state.ready_windows(124)
    assert ready.group == TopUpAllocationAggregator().group.name
    assert [event.log_index for event in ready.events] == [3, 4]
    assert [event.log_index for event in next_window.events] == [5]
    assert await subscriptions.unfollow(10, ["5"]) == []
    await db.close()
    monkeypatch.setattr(importer, "read_legacy", lambda *_: pytest.fail("read pickle twice"))
    await db.open(123)
    assert await subscriptions.targets(["5"]) == {-10}
    await db.close()
    legacy.write_bytes(b"runtime must never read me")
    await db.open(123)
    assert await subscriptions.targets(["5"]) == {-10}


def assert_empty_schema(path):
    with sqlite3.connect(path / "sentinel.sqlite3") as conn:
        assert conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == []


async def test_conflicting_subscriptions_roll_back_and_can_be_retried(tmp_path, database_factory):
    bot = {
        "runtime_identity": MANIFEST,
        "user_ids": [1, 2],
        "no_ids_to_chats": {"4": {1}, "5": {1}},
    }
    save_pickle(tmp_path, bot, {1: {"node_operators": {"04"}}, 2: {"node_operators": {"6"}}})
    with pytest.raises(ImportErrorDetail, match="disagree on 2"):
        await database_factory()
    assert_empty_schema(tmp_path)
    save_pickle(tmp_path, bot, {1: {"node_operators": {"04", "5"}}})
    subscriptions = Subscriptions(await database_factory())
    assert await subscriptions.following(1) == {"4", "5"}
    assert await subscriptions.following(2) == set()


async def test_missing_manifest_is_not_implicitly_adopted(tmp_path, database_factory):
    save_pickle(tmp_path, {"block": 0})
    with pytest.raises(ImportErrorDetail, match="Missing"):
        await database_factory()
    assert_empty_schema(tmp_path)


async def test_unrelated_database_is_not_claimed(tmp_path, database_factory):
    path = tmp_path / "sentinel.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE unrelated (id INTEGER)")
    with pytest.raises(RuntimeIdentityMismatch, match="no runtime identity"):
        await database_factory()
    with sqlite3.connect(path) as connection:
        assert connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall() == [("unrelated",)]


@pytest.mark.parametrize(
    "manifest",
    [
        None,
        {},
        {**MANIFEST, "chain_id": 2},
        {**MANIFEST, "module_address": "x"},
        {**MANIFEST, "module_type": ModuleType.CURATED.value},
    ],
)
async def test_invalid_pickle_identity_rolls_back_schema(tmp_path, manifest, database_factory):
    save_pickle(tmp_path, {"runtime_identity": manifest})
    with pytest.raises((RuntimeIdentityMismatch, ImportErrorDetail)):
        await database_factory()
    assert_empty_schema(tmp_path)


@pytest.fixture
async def pre_upgrade(database, request):
    import asyncio

    async with database.transaction() as session:
        session.add_all(
            [
                ChatMigrationRow(old_chat_id=-100, new_chat_id=-200),
                ChatMigrationRow(old_chat_id=-200, new_chat_id=-300),
            ]
        )
        await AlertmanagerOutbox(session).enqueue_new(
            "evm", "one", [("42", -300, "first"), ("42", -300, "second")], now=0
        )
        await AlertmanagerPreferences(session).set_enabled(
            -300, "evm", enabled=False, default_enabled=True
        )
    await database.close()
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS_PATH))
    config.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{database.path}")
    await asyncio.to_thread(command.downgrade, config, getattr(request, "param", "0003"))
    return database


@pytest.mark.parametrize("pre_upgrade", ["0002"], indirect=True)
async def test_corrupt_pickle_rolls_back_both_revisions_until_retry(tmp_path, pre_upgrade):
    legacy = tmp_path / "persistence.pkl"
    legacy.write_bytes(b"corrupt")
    with pytest.raises(ImportErrorDetail, match="Cannot read"):
        await pre_upgrade.open(123)
    with sqlite3.connect(pre_upgrade.path) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == ("0002",)
        assert conn.execute(
            "SELECT user_id, source_id FROM alertmanager_disabled_sources"
        ).fetchall() == [(-300, "evm")]
        assert "bot_id" not in {
            row[1] for row in conn.execute("PRAGMA table_info(runtime_identity)")
        }
    assert legacy.read_bytes() == b"corrupt"

    save_pickle(tmp_path, {"runtime_identity": MANIFEST, "block": 0})
    await pre_upgrade.open(123)
    state = ChainState(pre_upgrade)
    await state.load()
    # The legacy reader started at the head for a stored zero.
    assert state.processed_block is None
    async with pre_upgrade.session() as session:
        assert await AlertmanagerPreferences(session).for_chat(-300) == {"evm": False}
        assert await AlertmanagerOutbox(session).has_receipt("evm", "one", now=1000)


@pytest.mark.parametrize("sqlite_only", [True, False])
async def test_old_sqlite_keeps_outbox_and_only_adopts_after_atomic_cutover(
    tmp_path, pre_upgrade, monkeypatch, sqlite_only, database_factory
):
    db = pre_upgrade
    if not sqlite_only:
        save_pickle(
            tmp_path,
            {"runtime_identity": MANIFEST, "group_ids": {-100}, "no_ids_to_chats": {"42": {-200}}},
            {-100: {"node_operators": {42}}},
        )
    with pytest.raises(RuntimeIdentityMismatch, match="another runtime"):
        await database_factory(identity=replace(IDENTITY, chain_id=2))
    original = importer.populate

    async def fail(*args):
        await original(*args)
        raise RuntimeError("interrupted import")

    monkeypatch.setattr(importer, "populate", fail)
    with pytest.raises(RuntimeError, match="interrupted import"):
        await db.open(123)
    with sqlite3.connect(db.path) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == ("0003",)
        assert conn.execute("SELECT name FROM sqlite_master WHERE name='chats'").fetchall() == []
    monkeypatch.setattr(importer, "populate", original)
    await db.open(123)
    await db.close()
    with pytest.raises(RuntimeIdentityMismatch, match="another Telegram bot"):
        await db.open(456)
    await db.open(123)
    if not sqlite_only:
        assert await Subscriptions(db).targets(["42"]) == {-300}
    async with db.session() as session:
        assert await AlertmanagerPreferences(session).for_chat(-100) == {"evm": False}
        outbox = AlertmanagerOutbox(session)
        assert await outbox.has_receipt("evm", "one", now=1000)
        delivery = await outbox.next_pending(source_ids=frozenset({"evm"}))
        assert (delivery.id, delivery.chat_id, delivery.message) == (1, -300, "first")
        assert list(await session.scalars(select(PendingEventRow))) == []


async def test_import_preserves_nearest_destination_preference_along_redirects(pre_upgrade):
    with sqlite3.connect(pre_upgrade.path) as conn:
        # A late write under either retired ID may have escaped the old migration.
        conn.executemany(
            "INSERT INTO alertmanager_preferences (chat_id,source_id,enabled) VALUES (?,?,?)",
            [(-100, "other", True), (-200, "other", False), (-200, "evm", True)],
        )
        conn.execute("UPDATE alertmanager_deliveries SET chat_id=-100 WHERE id=1")
    await pre_upgrade.open(123)
    async with pre_upgrade.session() as session:
        assert await AlertmanagerPreferences(session).for_chat(-300) == {
            "evm": False,
            "other": False,
        }
        first = await AlertmanagerOutbox(session).next_pending(source_ids=frozenset({"evm"}))
        assert (first.chat_id, first.message) == (-300, "first")


async def test_import_refuses_cyclic_chat_history(pre_upgrade):
    with sqlite3.connect(pre_upgrade.path) as conn:
        conn.execute("INSERT INTO chat_migrations (old_chat_id,new_chat_id) VALUES (-300,-100)")
    with pytest.raises(ImportErrorDetail, match="Cyclic"):
        await pre_upgrade.open(123)
    with sqlite3.connect(pre_upgrade.path) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == ("0003",)
