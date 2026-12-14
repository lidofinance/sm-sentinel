import asyncio
import logging
from contextlib import suppress
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

from telegram import LinkPreviewOptions
from telegram.constants import ParseMode
from telegram.ext import AIORateLimiter, ApplicationBuilder, ContextTypes
from sentinel.app.alertmanager import AlertmanagerWebhookServer
from sentinel.app.alertmanager_storage import AlertmanagerOutbox, AlertmanagerPreferences
from sentinel.app.application import SentinelApplication
from sentinel.app.build_info import application_user_agent
from sentinel.app.contracts import discover_contract_addresses, log_discovered_addresses
from sentinel.app.context import BotContext
from sentinel.app.chat_migration import ChatMigrationService
from sentinel.app.database import SentinelDatabase
from sentinel.app.dry_run import DryRunDelivery
from sentinel.app.health import HealthServer, HealthState
from sentinel.app.logging import register_sensitive_environment, register_sensitive_values
from sentinel.app.module_adapter import build_module_adapter_from_addresses
from sentinel.app.runtime import BotRuntime
from sentinel.app.secrets import load_environment_files
from sentinel.app.storage import BotStorage, BotStorageCache, RuntimeIdentity, create_persistence
from sentinel.app.storage_migrations import migrate_top_up_allocation_windows
from sentinel.app.telegram_adapters import (
    TelegramNotificationHandler,
    TelegramNotificationSink,
)
from sentinel.app.telegram_bot import SentinelBot
from sentinel.chain import SharedChainConnection
from sentinel.config import load_config_from_env, set_config
from sentinel.utils import normalize_block_number
from sentinel.handlers.errors import error_handler, build_error_callback
from sentinel.services.alertmanager import AlertmanagerDeliveryService
from sentinel.services.subscription import (
    ModuleRuntimeSupervisor,
)
from sentinel.jobs import JobContext
from sentinel.rpc_provider import (
    FallbackAsyncWeb3,
    FallbackRequestProvider,
    FallbackSubscriptionProvider,
    RpcEndpointPool,
)
from sentinel.metrics import (
    DEFAULT_METRICS,
    MetricsHTTPXRequest,
    RpcMetricsMiddleware,
)

logger = logging.getLogger(__name__)


def _resolve_backfill_start_block(
    configured_block: int | None,
    persisted_block: object | None,
) -> int:
    if configured_block is not None:
        return configured_block
    if persisted_block is None:
        return 0

    checkpoint = normalize_block_number(persisted_block)
    return checkpoint + 1 if checkpoint > 0 else 0


async def _bind_persistence_runtime(
    application: SentinelApplication,
    runtime_identity: RuntimeIdentity,
) -> None:
    persistence = application.persistence
    if persistence is None:
        raise RuntimeError("Persistence is required for runtime identity binding")
    if not runtime_identity.bind(application.bot_data):
        return

    await application.update_persistence()
    await persistence.flush()
    logger.info(
        "Bound persistence to runtime identity",
        extra={"runtime_identity": runtime_identity.to_dict()},
    )


async def _persist_initial_checkpoint(
    application: SentinelApplication,
    module_supervisor: ModuleRuntimeSupervisor,
) -> int:
    persistence = application.persistence
    if persistence is None:
        raise RuntimeError("Persistence is required for the initial chain checkpoint")

    initial_checkpoint = await module_supervisor.establish_initial_checkpoint()
    await application.update_persistence()
    await persistence.flush()
    return initial_checkpoint


async def create_runtime() -> BotRuntime:
    secret_bundle = load_environment_files()
    cfg = load_config_from_env()
    register_sensitive_environment()
    register_sensitive_values(
        cfg.token,
        *cfg.web3_socket_providers,
        *(key for source in cfg.alertmanager_webhook_sources for key in source.keys),
    )
    logger.info(
        "Runtime configuration loaded",
        extra={
            "event": "configuration_loaded",
            "config": {
                "module_address": cfg.module_address,
                "rpc_endpoints": [
                    urlsplit(provider).hostname for provider in cfg.web3_socket_providers
                ],
                "healthcheck_host": cfg.healthcheck_host,
                "healthcheck_port": cfg.healthcheck_port,
                "filestorage_path": cfg.filestorage_path,
                "block_batch_size": cfg.block_batch_size,
                "admin_count": len(cfg.admin_ids),
                "dry_run": cfg.dry_run,
                "alertmanager_source_count": len(cfg.alertmanager_webhook_sources),
                "secret_bundle_version": (None if secret_bundle is None else secret_bundle.version),
            },
        },
    )
    DEFAULT_METRICS.secrets.set_version(None if secret_bundle is None else secret_bundle.version)
    health = HealthState()
    health_server = HealthServer(
        health,
        host=cfg.healthcheck_host,
        port=cfg.healthcheck_port,
    )
    health_server.start()
    heartbeat_task = asyncio.create_task(health.heartbeat_loop())

    rpc_endpoint_pool = RpcEndpointPool(cfg.web3_socket_providers)
    reads_provider = FallbackRequestProvider(
        rpc_endpoint_pool, role="reads", observer=DEFAULT_METRICS.rpc
    )
    backfill_ws_provider = FallbackRequestProvider(
        rpc_endpoint_pool, role="backfill", observer=DEFAULT_METRICS.rpc
    )
    rpc_provider = FallbackAsyncWeb3(reads_provider)
    rpc_provider.middleware_onion.inject(RpcMetricsMiddleware, name="rpc_metrics", layer=0)
    backfill_provider = FallbackAsyncWeb3(backfill_ws_provider)
    backfill_provider.middleware_onion.inject(RpcMetricsMiddleware, name="rpc_metrics", layer=0)
    subscription_provider: FallbackSubscriptionProvider | None = None

    def create_subscription_w3() -> FallbackAsyncWeb3:
        nonlocal subscription_provider
        subscription_provider = FallbackSubscriptionProvider(
            rpc_endpoint_pool,
            role="subscription",
            observer=DEFAULT_METRICS.rpc,
        )
        subscription_w3 = FallbackAsyncWeb3(subscription_provider)
        subscription_w3.middleware_onion.inject(RpcMetricsMiddleware, name="rpc_metrics", layer=0)
        return subscription_w3

    try:
        await reads_provider.validate_endpoint_chain_ids()
        chain_id = rpc_endpoint_pool.chain_id
        if chain_id is None:
            raise RuntimeError("RPC chain ID is unavailable after endpoint validation")
        addresses = await discover_contract_addresses(rpc_provider, cfg.module_address)
        log_discovered_addresses(addresses)
        set_config(cfg)

        if cfg.token is None:
            raise RuntimeError("TOKEN must be configured")

        storage_path = Path(cfg.filestorage_path)
        storage_path.mkdir(parents=True, exist_ok=True)

        persistence = create_persistence(storage_path)

        context_types = ContextTypes(context=BotContext)
        telegram_httpx_kwargs = {"headers": {"User-Agent": application_user_agent()}}
        bot = SentinelBot(
            token=cfg.token,
            request=MetricsHTTPXRequest(
                DEFAULT_METRICS.telegram, httpx_kwargs=telegram_httpx_kwargs
            ),
            get_updates_request=MetricsHTTPXRequest(
                DEFAULT_METRICS.telegram, httpx_kwargs=telegram_httpx_kwargs
            ),
            rate_limiter=AIORateLimiter(max_retries=5),
        )

        application = cast(
            SentinelApplication,
            ApplicationBuilder()
            .application_class(SentinelApplication)
            .bot(bot)
            .context_types(context_types)
            .persistence(persistence)
            .build(),
        )

        chain = SharedChainConnection(rpc_provider)
        module_adapter = build_module_adapter_from_addresses(
            addresses, rpc_provider, cfg.module_ui_url, chain
        )

        storage_cache = BotStorageCache()

        def storage() -> BotStorage:
            return storage_cache.get(application.bot_data)

        notification_sink = TelegramNotificationSink(application)
        module_supervisor = ModuleRuntimeSupervisor(
            create_subscription_w3,
            config=cfg,
            chain=chain,
            health=health,
            module_adapter=module_adapter,
            storage=storage,
            emit_notification=notification_sink.emit,
            backfill_w3=backfill_provider,
        )
        dry_run = DryRunDelivery(bot, storage, cfg.admin_ids) if cfg.dry_run else None
        notification_handler = TelegramNotificationHandler(
            application,
            lambda: module_supervisor.event_messages,
            dry_run=dry_run,
        )
        job_context = JobContext(
            config=cfg,
            digest_names=module_supervisor.digest_names,
            secret_bundle=secret_bundle,
        )

        async def send_alert_message(chat_id: int, message: str) -> None:
            await application.bot.send_message(
                chat_id=chat_id,
                text=message,
                parse_mode=ParseMode.MARKDOWN_V2,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )

        runtime_identity = RuntimeIdentity(
            chain_id=chain_id,
            module_address=addresses.module,
            module_type=addresses.module_type,
        )
        database = SentinelDatabase(storage_path / "sentinel.sqlite3", runtime_identity)
        chat_migrations = ChatMigrationService(
            application, database, repositories=(AlertmanagerOutbox, AlertmanagerPreferences)
        )
        alertmanager_service = AlertmanagerDeliveryService(
            metrics=DEFAULT_METRICS.alertmanager,
            source_ids=frozenset(source.source_id for source in cfg.alertmanager_webhook_sources),
            chain_id=chain_id,
            explorers=cfg.explorers,
            module_adapter=module_adapter,
            database=database,
            chat_migrations=chat_migrations,
            resolve_chats=lambda operator_id: storage().resolve_target_chats({operator_id}),
            send_message=send_alert_message,
            dry_run=dry_run,
        )
        alertmanager_server = AlertmanagerWebhookServer(
            metrics=DEFAULT_METRICS.alertmanager,
            sources=cfg.alertmanager_webhook_sources,
            service=alertmanager_service,
            host=cfg.alertmanager_webhook_host,
            port=cfg.alertmanager_webhook_port,
        )

        runtime = BotRuntime(
            application=application,
            module_supervisor=module_supervisor,
            notification_handler=notification_handler,
            job_context=job_context,
            chain=chain,
            health=health,
            health_server=health_server,
            heartbeat_task=heartbeat_task,
            runtime_identity=runtime_identity,
            chat_migrations=chat_migrations,
            alertmanager_service=alertmanager_service,
            alertmanager_server=alertmanager_server,
            database=database,
        )
        application.attach_runtime(runtime)
        return runtime
    except BaseException as exc:
        health.mark_fatal_error(exc)
        health_server.stop()
        heartbeat_task.cancel()
        with suppress(asyncio.CancelledError):
            await heartbeat_task
        for provider in (
            subscription_provider,
            reads_provider,
            backfill_ws_provider,
        ):
            if provider is None:
                continue
            with suppress(Exception):
                await provider.disconnect()
        raise


async def _run(runtime: BotRuntime) -> None:
    application = runtime.application
    module_supervisor = runtime.module_supervisor
    job_context = runtime.job_context
    cfg = runtime.config

    updater = application.updater
    if updater is None:
        raise RuntimeError("Application updater is not configured; cannot start polling")

    await application.initialize()
    await application.start()
    application.add_error_handler(error_handler)

    heartbeat_task = runtime.heartbeat_task
    module_supervisor_task: asyncio.Task[None] | None = None
    worker: asyncio.Task[None] | None = None
    polling_started = False
    try:
        await _bind_persistence_runtime(application, runtime.runtime_identity)
        await runtime.database.open()
        await runtime.chat_migrations.recover()
        persisted_block = application.bot_data.get("block")
        # PTB replaces bot_data during initialize(). Bind scrapes to the restored storage.
        storage = module_supervisor.ensure_state_containers()
        migrate_top_up_allocation_windows(storage.aggregation_windows)
        DEFAULT_METRICS.chain.bind(
            health=runtime.health, processed_block=lambda: storage.block.value
        )
        DEFAULT_METRICS.aggregation.bind(lambda: len(storage.aggregation_windows.pending()))
        runtime.health.mark_warmup_started()
        try:
            await runtime.module_adapter.warm_up()
        except Exception as exc:
            runtime.health.mark_warmup_failed(exc)
            logger.warning("Failed to warm up module adapter cache", exc_info=True)
        else:
            runtime.health.mark_warmup_complete()

        application.bot_data["admin_ids"] = cfg.admin_ids

        block_from = _resolve_backfill_start_block(
            cfg.block_from,
            persisted_block,
        )

        logger.info(
            "Bot started. Backfill start block: %s",
            block_from,
        )

        error_callback = build_error_callback(application)
        await updater.start_polling(error_callback=error_callback)
        polling_started = True
        runtime.health.mark_polling_started()
        module_supervisor.setup_signal_handlers(asyncio.get_running_loop())

        # Start the live subscription first, then backfill up to a post-subscribe head.
        # This avoids missing blocks mined while historical catch-up is running.
        module_supervisor_task = asyncio.create_task(module_supervisor.subscribe())
        await _wait_for_subscription_start(module_supervisor, module_supervisor_task)

        if block_from == 0:
            initial_checkpoint = await _persist_initial_checkpoint(
                application,
                module_supervisor,
            )
            logger.info(
                "Historical backfill skipped. Initial checkpoint established at block: %s",
                initial_checkpoint,
            )

        runtime.health.mark_startup_complete()
        if block_from != 0:
            runtime.health.mark_catchup_started()
            await module_supervisor.catch_up_from(block_from)
            runtime.health.mark_catchup_complete()

        await job_context.schedule(application)

        if cfg.alertmanager_webhook_sources:
            await runtime.alertmanager_service.refresh_queue_metrics()
            worker = asyncio.create_task(
                runtime.alertmanager_service.run(), name="alertmanager-delivery"
            )
        await runtime.alertmanager_server.start()
        runtime.health.mark_alertmanager_ready()
        tasks = {module_supervisor_task}
        if worker is not None:
            tasks.add(worker)
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if worker is not None and worker in done:
            await worker
            raise RuntimeError("Alertmanager delivery worker stopped unexpectedly")
        await module_supervisor_task
    except asyncio.CancelledError:  # pragma: no cover - shutdown guard
        pass
    except Exception as exc:
        runtime.health.mark_fatal_error(exc)
        raise
    finally:
        try:
            runtime.health.mark_shutdown_requested()
            runtime.health.mark_alertmanager_not_ready()
            try:
                await runtime.alertmanager_server.stop()
            finally:
                if worker is not None:
                    worker.cancel()
                    with suppress(asyncio.CancelledError, Exception):
                        await worker
                # Ensure shutdown never hangs on unexpected failures (e.g., subscription startup timeouts).
                module_supervisor.request_shutdown()
                if module_supervisor_task is not None and not module_supervisor_task.done():
                    module_supervisor_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await module_supervisor_task
                heartbeat_task.cancel()
                with suppress(asyncio.CancelledError):
                    await heartbeat_task
                await module_supervisor.close()
                if polling_started:
                    await updater.stop()
                await application.stop()
                await runtime.chain.close()
                await application.shutdown()
                runtime.health_server.stop()
        finally:
            await runtime.database.close()


async def run(runtime: BotRuntime) -> None:
    await _run(runtime)


async def _wait_for_subscription_start(
    module_supervisor: ModuleRuntimeSupervisor,
    supervisor_task: asyncio.Task[None],
) -> None:
    subscribed_task = asyncio.create_task(module_supervisor.wait_until_subscribed())
    try:
        done, _ = await asyncio.wait(
            {subscribed_task, supervisor_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if supervisor_task in done:
            await supervisor_task
            raise RuntimeError("Subscription supervisor stopped before startup completed")
        await subscribed_task
    finally:
        if not subscribed_task.done():
            subscribed_task.cancel()
            with suppress(asyncio.CancelledError):
                await subscribed_task
