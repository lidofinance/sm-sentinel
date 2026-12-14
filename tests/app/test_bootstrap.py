import asyncio
import json
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from prometheus_client import CollectorRegistry, generate_latest
from sentinel.alertmanager_auth import AlertmanagerSource
from sentinel.app.bootstrap import (
    _run,
    _wait_for_subscription_start,
    create_runtime,
)
from sentinel.app.database import SentinelDatabase
from sentinel.app.health import HealthState
from sentinel.app.runtime import BotRuntime
from sentinel.metrics import AppMetrics
from sentinel.services.subscription import _resolve_backfill_start_block
from telegram import Update


@pytest.mark.parametrize(
    ("configured_block", "persisted_block", "expected"),
    [
        (None, None, 0),
        (None, 0, 1),
        (None, 42, 43),
        (100, None, 100),
        (0, 42, 0),
    ],
)
def test_resolve_backfill_start_block(
    configured_block: int | None,
    persisted_block: int | None,
    expected: int,
):
    assert _resolve_backfill_start_block(configured_block, persisted_block) == expected


@pytest.mark.asyncio
async def test_runtime_identity_mismatch_stops_before_polling_and_cleans_up(database):
    await database.close()
    current_identity = replace(database.identity, chain_id=560048)
    updater = SimpleNamespace(start_polling=AsyncMock(), stop=AsyncMock())
    application = SimpleNamespace(
        updater=updater,
        bot=SimpleNamespace(id=123),
        initialize=AsyncMock(),
        start=AsyncMock(),
        stop=AsyncMock(),
        shutdown=AsyncMock(),
        add_error_handler=MagicMock(),
    )
    heartbeat_task = asyncio.create_task(asyncio.Event().wait())
    health = HealthState()
    module_supervisor = SimpleNamespace(
        cfg=SimpleNamespace(admin_ids=set(), block_from=None),
        request_shutdown=MagicMock(),
        close=AsyncMock(),
    )
    health_server = SimpleNamespace(stop=MagicMock())
    runtime = cast(
        BotRuntime,
        SimpleNamespace(
            application=application,
            module_supervisor=module_supervisor,
            job_context=MagicMock(),
            config=module_supervisor.cfg,
            module_adapter=MagicMock(),
            health=health,
            heartbeat_task=heartbeat_task,
            chain=SimpleNamespace(close=AsyncMock()),
            health_server=health_server,
            database=SentinelDatabase(database.path, current_identity),
            alertmanager_server=SimpleNamespace(start=AsyncMock(), stop=AsyncMock()),
        ),
    )

    try:
        with pytest.raises(RuntimeError, match="another runtime"):
            await _run(runtime)
    finally:
        if not heartbeat_task.done():
            heartbeat_task.cancel()
            await asyncio.gather(heartbeat_task, return_exceptions=True)

    updater.start_polling.assert_not_awaited()
    updater.stop.assert_not_awaited()
    application.start.assert_not_awaited()
    application.stop.assert_not_awaited()
    application.shutdown.assert_awaited_once()
    module_supervisor.close.assert_awaited_once()
    health_server.stop.assert_called_once()
    assert "another runtime" in (health.snapshot().fatal_error or "")


async def test_missing_operator_snapshot_stops_before_polling(monkeypatch):
    from sentinel.app import bootstrap

    monkeypatch.setattr(bootstrap, "DEFAULT_METRICS", AppMetrics(CollectorRegistry()))
    runtime = MagicMock()
    runtime.application = AsyncMock()
    runtime.application.add_error_handler = MagicMock()
    runtime.database = AsyncMock()
    runtime.chain_state.load = AsyncMock()
    runtime.module_adapter.warm_up = AsyncMock(
        side_effect=RuntimeError("operator count unavailable")
    )
    runtime.health = HealthState()
    runtime.alertmanager_server.stop = AsyncMock()
    runtime.module_supervisor.close = AsyncMock()
    runtime.chain.close = AsyncMock()
    runtime.heartbeat_task = asyncio.create_task(asyncio.Event().wait())

    with pytest.raises(RuntimeError, match="operator count unavailable"):
        await _run(runtime)

    runtime.application.updater.start_polling.assert_not_awaited()
    runtime.module_supervisor.subscribe.assert_not_called()
    runtime.database.close.assert_awaited_once()
    assert runtime.health.snapshot().warmup_error == "operator count unavailable"
    assert runtime.heartbeat_task.cancelled()


@pytest.mark.asyncio
async def test_subscription_start_propagates_early_supervisor_failure():
    never_subscribed = asyncio.Event()
    supervisor = SimpleNamespace(wait_until_subscribed=never_subscribed.wait)

    async def fail_supervisor():
        await asyncio.sleep(0)
        raise RuntimeError("subscription setup failed")

    supervisor_task = asyncio.create_task(fail_supervisor())

    with pytest.raises(RuntimeError, match="subscription setup failed"):
        await _wait_for_subscription_start(supervisor, supervisor_task)


@pytest.mark.parametrize(
    ("token", "module_id"),
    [("a" * 43, 3), (None, 3), (None, None), ("a" * 43, None)],
)
@pytest.mark.parametrize("dry_run", [False, True])
async def test_webhook_is_bound_to_validated_rpc_and_discovered_module(
    monkeypatch, tmp_path, fake_contract_addresses, token, module_id, dry_run
):
    from sentinel.app import bootstrap

    monkeypatch.setenv("WEB3_SOCKET_PROVIDERS", "wss://example.invalid/ws")
    monkeypatch.setenv("MODULE_ADDRESS", "0x0000000000000000000000000000000000000001")
    monkeypatch.setenv("TOKEN", "123:TEST")
    monkeypatch.setenv("FILESTORAGE_PATH", str(tmp_path))
    monkeypatch.delenv("ALERTMANAGER_WEBHOOK_SOURCES", raising=False)
    monkeypatch.setenv("DRY_RUN", str(dry_run))
    if token:
        monkeypatch.setenv("ALERTMANAGER_WEBHOOK_SOURCES", json.dumps({"evm": [token]}))
    monkeypatch.setattr("sentinel.config._CONFIG", None)
    monkeypatch.setattr(bootstrap, "load_environment_files", lambda: None)
    monkeypatch.setattr(bootstrap, "HealthServer", MagicMock())
    registry = CollectorRegistry()
    monkeypatch.setattr(bootstrap, "DEFAULT_METRICS", AppMetrics(registry))
    pool = SimpleNamespace(chain_id=560048)
    monkeypatch.setattr(bootstrap, "RpcEndpointPool", MagicMock(return_value=pool))
    provider = SimpleNamespace(
        validate_endpoint_chain_ids=AsyncMock(),
        disconnect=AsyncMock(),
    )
    monkeypatch.setattr(bootstrap, "FallbackRequestProvider", MagicMock(return_value=provider))
    monkeypatch.setattr(bootstrap, "FallbackAsyncWeb3", MagicMock())
    addresses = replace(fake_contract_addresses(), staking_module_id=module_id)
    monkeypatch.setattr(bootstrap, "discover_contract_addresses", AsyncMock(return_value=addresses))
    adapter_factory = MagicMock()
    monkeypatch.setattr(bootstrap, "build_module_adapter_from_addresses", adapter_factory)
    monkeypatch.setattr(bootstrap, "ModuleRuntimeSupervisor", MagicMock())
    monkeypatch.setattr(bootstrap, "JobContext", MagicMock())
    service_factory = MagicMock()
    monkeypatch.setattr(bootstrap, "AlertmanagerDeliveryService", service_factory)
    server_factory = MagicMock()
    monkeypatch.setattr(bootstrap, "AlertmanagerWebhookServer", server_factory)

    runtime = await create_runtime()
    try:
        assert isinstance(runtime.application.bot, bootstrap.SentinelBot)
        provider.validate_endpoint_chain_ids.assert_awaited_once()
        assert adapter_factory.call_args.args[0] is addresses
        server_factory.assert_called_once()
        service_factory.assert_called_once()
        arguments = service_factory.call_args.kwargs
        assert arguments["chain_id"] == 560048
        assert arguments["module_adapter"] is adapter_factory.return_value
        assert arguments["database"] is runtime.database
        assert runtime.database.path == tmp_path / "sentinel.sqlite3"
        assert runtime.application.persistence is None
        assert (arguments["dry_run"] is not None) is dry_run
        assert runtime.notification_handler._dry_run is arguments["dry_run"]
        expected_sources = () if token is None else (AlertmanagerSource("evm", (token,)),)
        assert arguments["source_ids"] == frozenset(source.source_id for source in expected_sources)
        assert server_factory.call_args.kwargs["sources"] == expected_sources
        assert server_factory.call_args.kwargs["service"] is runtime.alertmanager_service
        assert runtime.alertmanager_service is service_factory.return_value
        assert runtime.alertmanager_server is server_factory.return_value
        # Metrics are available even before the Telegram bot and SQLite are initialized.
        await asyncio.to_thread(generate_latest, registry)
        await runtime.database.open(123)
        await runtime.subscriptions.follow(100, "private", ["477"])
        assert await runtime.subscriptions.targets(["477"]) == {100}
        assert runtime.application.bot_data == {}
        assert runtime.application.chat_data == {}
        assert not (tmp_path / "persistence.pkl").exists()
    finally:
        await runtime.database.close()
        runtime.heartbeat_task.cancel()
        await asyncio.gather(runtime.heartbeat_task, return_exceptions=True)


@pytest.mark.parametrize(
    "worker_fails, enabled, stop_fails",
    [(True, True, False), (False, True, False), (False, False, False), (False, True, True)],
)
async def test_runtime_supervises_delivery_worker(monkeypatch, worker_fails, enabled, stop_fails):
    from sentinel.app import bootstrap

    registry = CollectorRegistry()
    monkeypatch.setattr(bootstrap, "DEFAULT_METRICS", AppMetrics(registry))
    started = asyncio.Event()
    health = HealthState()
    health.mark_subscription_active()

    recovered = asyncio.Event()
    recovery = AsyncMock(side_effect=recovered.set)
    worker_started = asyncio.Event()
    worker_stopped = asyncio.Event()

    async def run_worker():
        assert recovered.is_set()
        worker_started.set()
        try:
            await started.wait()
            assert health.snapshot().ready is True
            if worker_fails:
                raise RuntimeError("delivery worker failed")
            await asyncio.Event().wait()
        finally:
            worker_stopped.set()

    async def start_receiver():
        assert registry.get_sample_value("sentinel_chain_processed_block") == 42
        snapshot = health.snapshot()
        assert snapshot.startup_complete is True
        assert snapshot.alertmanager_ready is False
        assert snapshot.ready is False
        started.set()

    async def subscription():
        await started.wait()
        assert health.snapshot().ready is True
        if enabled:
            await worker_started.wait()
        if worker_fails:
            await asyncio.Event().wait()

    service = SimpleNamespace(
        run=AsyncMock(side_effect=run_worker), refresh_queue_metrics=AsyncMock()
    )
    server = SimpleNamespace(
        start=AsyncMock(side_effect=start_receiver),
        stop=AsyncMock(side_effect=RuntimeError("receiver cleanup failed") if stop_fails else None),
    )
    application = SimpleNamespace(
        updater=SimpleNamespace(
            start_polling=AsyncMock(
                side_effect=lambda **_: recovered.is_set() or pytest.fail("polling before recovery")
            ),
            stop=AsyncMock(),
        ),
        bot=SimpleNamespace(id=123),
        initialize=AsyncMock(),
        start=AsyncMock(),
        stop=AsyncMock(),
        shutdown=AsyncMock(),
        add_error_handler=MagicMock(),
    )
    supervisor = SimpleNamespace(
        cfg=SimpleNamespace(
            admin_ids=set(), block_from=0, alertmanager_webhook_sources=("evm",) if enabled else ()
        ),
        setup_signal_handlers=MagicMock(),
        subscribe=AsyncMock(side_effect=subscription),
        request_shutdown=MagicMock(),
        close=AsyncMock(),
    )
    heartbeat_task = asyncio.create_task(asyncio.Event().wait())
    runtime = cast(
        BotRuntime,
        SimpleNamespace(
            application=application,
            module_supervisor=supervisor,
            job_context=SimpleNamespace(schedule=AsyncMock()),
            config=supervisor.cfg,
            module_adapter=SimpleNamespace(warm_up=AsyncMock()),
            health=health,
            heartbeat_task=heartbeat_task,
            chain=SimpleNamespace(close=AsyncMock()),
            health_server=SimpleNamespace(stop=MagicMock()),
            chain_state=SimpleNamespace(load=recovery, processed_block=42, pending_windows=2),
            database=SimpleNamespace(open=AsyncMock(), close=AsyncMock()),
            alertmanager_server=server,
            alertmanager_service=service,
        ),
    )
    monkeypatch.setattr(bootstrap, "_wait_for_subscription_start", AsyncMock())
    with (
        pytest.raises(RuntimeError, match="delivery worker failed")
        if worker_fails
        else pytest.raises(RuntimeError, match="receiver cleanup failed")
        if stop_fails
        else nullcontext()
    ):
        await _run(runtime)
    recovery.assert_awaited_once()
    runtime.database.open.assert_awaited_once_with(123)
    assert (
        Update.MY_CHAT_MEMBER
        in application.updater.start_polling.await_args.kwargs["allowed_updates"]
    )
    assert registry.get_sample_value("sentinel_aggregation_pending_windows") == 2
    assert service.run.await_count == int(enabled)
    assert service.refresh_queue_metrics.await_count == int(enabled)
    assert worker_stopped.is_set() is enabled
    server.start.assert_awaited_once()
    server.stop.assert_awaited_once()
    supervisor.close.assert_awaited_once()
    application.shutdown.assert_awaited_once()
    assert heartbeat_task.cancelled()
    assert health.snapshot().alertmanager_ready is False
