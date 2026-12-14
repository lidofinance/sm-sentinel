from collections.abc import Mapping
from dataclasses import dataclass
import logging
from typing import TYPE_CHECKING, Any, ClassVar

from eth_typing import ChecksumAddress

from sentinel.app.contracts import ContractABIs, ContractAddresses, _find_staking_module_id
from sentinel.chain import SharedChainConnection
from sentinel.module_types import ModuleType
from sentinel.modules.texts import BotTexts

if TYPE_CHECKING:
    from sentinel.models import Event, EventHandler
    from sentinel.modules.aggregation import EventAggregator
    from sentinel.modules.event_engine import EventMessageEngineBase

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class EventSource:
    name: str
    address: ChecksumAddress
    event_names: frozenset[str] | None = None


@dataclass(frozen=True, slots=True)
class NodeOperatorOption:
    id: int
    label: str


class BaseModuleAdapter:
    module_type: ClassVar[ModuleType]
    module_name: ClassVar[str] = "Module"
    ui_label: ClassVar[str] = "Module UI"
    texts: ClassVar[BotTexts]

    def __init__(
        self,
        *,
        addresses: ContractAddresses,
        contracts: Any,
        module_ui_url: str | None,
        contract_abis: ContractABIs,
        chain: SharedChainConnection,
    ) -> None:
        self.addresses = addresses
        self.contracts = contracts
        self.contract_abis = contract_abis
        self.chain = chain
        self.module_ui_url = module_ui_url
        self._staking_module_id = addresses.staking_module_id
        self.operator_snapshot_block: int | None = None
        self._operator_count = 0

    @property
    def event_handlers(self) -> Mapping[str, "EventHandler"]:
        raise NotImplementedError

    def catalog_events(self) -> set[str]:
        return {
            name
            for name, handler in self.event_handlers.items()
            if handler.enabled_notification is not None
        }

    def event_sources(self) -> tuple[EventSource, ...]:
        raise NotImplementedError

    def topic_abis(self) -> tuple[list[dict], ...]:
        raise NotImplementedError

    def build_event_list_text(self) -> str:
        return self.texts.build_event_list_text(self.catalog_events(), self.module_ui_url)

    def event_aggregators(self) -> tuple["EventAggregator", ...]:
        return ()

    def build_event_messages(self) -> "EventMessageEngineBase":
        raise NotImplementedError

    async def warm_up(self) -> None:
        """Read the operator directory at one block before Telegram starts polling."""
        async with self.chain as w3:
            block = await w3.eth.get_block_number()
            count = await self.contracts.module.functions.getNodeOperatorsCount().call(
                block_identifier=block
            )
            # Registration can occur between address discovery and this snapshot.
            if self._staking_module_id is None:
                await self.refresh_staking_module_id(block=block)
            await self._load_operator_names(block, count)
            self._operator_count = count
            self.operator_snapshot_block = block

    async def _load_operator_names(self, block: int, count: int) -> None:
        """Only modules with an operator registry need to load names."""

    async def update_operator_count(self, event: "Event") -> None:
        if self._after_snapshot(event) and event.address.lower() == self.addresses.module.lower():
            self._operator_count = max(self._operator_count, int(event.args["nodeOperatorId"]) + 1)

    async def discover_module_id(self, event: "Event") -> None:
        if event.address.lower() == self.addresses.module.lower():
            await self.refresh_staking_module_id(block=event.block)

    def _after_snapshot(self, event: "Event") -> bool:
        return self.operator_snapshot_block is None or event.block > self.operator_snapshot_block

    def is_valid_operator_id(self, operator_id: int) -> bool:
        return 0 <= operator_id < self._operator_count

    @property
    def staking_module_id(self) -> int | None:
        """Current registration ID, including discoveries made after startup."""
        return self._staking_module_id

    def staking_module_id_matches(self, event: "Event") -> bool:
        return event.args["stakingModuleId"] == self.staking_module_id

    async def refresh_staking_module_id(self, *, block: int | str = "latest") -> None:
        if self._staking_module_id is not None:
            return

        try:
            async with self.chain:
                modules = await self.contracts.staking_router.functions.getStakingModules().call(
                    block_identifier=block
                )
        except Exception:
            logger.warning(
                "Failed to refresh %s staking module ID", self.module_name, exc_info=True
            )
            return

        module_id = _find_staking_module_id(modules, self.addresses.module)
        if module_id is None:
            return

        self._staking_module_id = module_id
        logger.info("Discovered %s staking module ID: %s", self.module_name, module_id)

    def node_operator_label(self, operator_id: int) -> str:
        name = self.node_operator_name(operator_id)
        return f"#{operator_id} - {name}" if name else f"#{operator_id}"

    def node_operator_name(self, operator_id: int) -> str | None:
        return None

    def node_operator_options(self) -> tuple[NodeOperatorOption, ...]:
        return ()
