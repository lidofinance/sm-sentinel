from asyncio import Task
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sentinel.config import Config

if TYPE_CHECKING:
    from sentinel.app.alertmanager import AlertmanagerWebhookServer
    from sentinel.app.application import SentinelApplication
    from sentinel.app.chain_state import ChainState
    from sentinel.app.chats import Subscriptions
    from sentinel.app.database import SentinelDatabase
    from sentinel.app.health import HealthServer, HealthState
    from sentinel.app.telegram_adapters import TelegramNotificationHandler
    from sentinel.chain import SharedChainConnection
    from sentinel.jobs import JobContext
    from sentinel.modules.base import BaseModuleAdapter
    from sentinel.services.alertmanager import AlertmanagerDeliveryService
    from sentinel.services.subscription import ModuleRuntimeSupervisor


@dataclass(slots=True)
class BotRuntime:
    """Lightweight container for the long-lived bot context."""

    application: "SentinelApplication"
    module_supervisor: "ModuleRuntimeSupervisor"
    notification_handler: "TelegramNotificationHandler"
    job_context: "JobContext"
    chain: "SharedChainConnection"
    health: "HealthState"
    health_server: "HealthServer"
    heartbeat_task: Task[None]
    chain_state: "ChainState"
    alertmanager_service: "AlertmanagerDeliveryService"
    alertmanager_server: "AlertmanagerWebhookServer"
    database: "SentinelDatabase"
    subscriptions: "Subscriptions"

    @property
    def config(self) -> Config:
        return self.module_supervisor.cfg

    @property
    def module_adapter(self) -> "BaseModuleAdapter":
        return self.module_supervisor.module_runtime.module_adapter
