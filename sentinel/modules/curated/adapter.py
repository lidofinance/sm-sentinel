from collections.abc import Mapping
import logging
from dataclasses import dataclass
from typing import ClassVar

from web3 import AsyncWeb3

from sentinel.app.contracts import (
    CURATED_CONTRACT_ABIS,
    ContractAddresses,
    CuratedContractABIs,
    CuratedContractAddresses,
)
from sentinel.chain import SharedChainConnection
from sentinel.models import Event, EventHandler
from sentinel.module_types import ModuleType
from sentinel.modules.base import BaseModuleAdapter, EventSource, NodeOperatorOption
from sentinel.modules.curated.texts import CuratedTexts
from sentinel.modules.distribution import DISTRIBUTION_REPORT_EVENTS
from sentinel.modules.formatting import read_field

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class CuratedModuleContracts:
    module: object
    accounting: object
    parameters_registry: object
    fee_distributor: object
    exit_penalties: object
    meta_registry: object
    lido_locator: object
    staking_router: object
    vebo: object


class CuratedModuleAdapter(BaseModuleAdapter):
    module_type: ClassVar[ModuleType] = ModuleType.CURATED
    module_name: ClassVar[str] = "Curated Module"
    ui_label: ClassVar[str] = "Curated Module UI"
    texts = CuratedTexts

    def __init__(
        self,
        *,
        addresses: CuratedContractAddresses,
        contracts: CuratedModuleContracts,
        module_ui_url: str | None,
        contract_abis: CuratedContractABIs,
        chain: SharedChainConnection,
    ) -> None:
        if addresses.module_type != ModuleType.CURATED:
            raise RuntimeError(f"Expected curated module, got {addresses.module_type!s}")
        super().__init__(
            addresses=addresses,
            contracts=contracts,
            module_ui_url=module_ui_url,
            contract_abis=contract_abis,
            chain=chain,
        )
        self.curated_addresses = addresses
        self.curated_contract_abis = contract_abis
        self._node_operator_names: dict[int, str | None] = {}
        self._metadata_positions: dict[int, tuple[int, int]] = {}

    @staticmethod
    def contract_abis_for(addresses: ContractAddresses) -> CuratedContractABIs:
        _ = addresses
        return CURATED_CONTRACT_ABIS

    @staticmethod
    def build_contracts(
        w3: AsyncWeb3,
        addresses: CuratedContractAddresses,
        contract_abis: CuratedContractABIs,
    ) -> CuratedModuleContracts:
        return CuratedModuleContracts(
            module=w3.eth.contract(
                address=addresses.module,
                abi=contract_abis.module,
                decode_tuples=True,
            ),
            accounting=w3.eth.contract(
                address=addresses.accounting,
                abi=contract_abis.accounting,
                decode_tuples=True,
            ),
            parameters_registry=w3.eth.contract(
                address=addresses.parameters_registry,
                abi=contract_abis.parameters_registry,
                decode_tuples=True,
            ),
            fee_distributor=w3.eth.contract(
                address=addresses.fee_distributor,
                abi=contract_abis.fee_distributor,
            ),
            exit_penalties=w3.eth.contract(
                address=addresses.exit_penalties,
                abi=contract_abis.exit_penalties,
            ),
            meta_registry=w3.eth.contract(
                address=addresses.meta_registry,
                abi=contract_abis.meta_registry,
                decode_tuples=True,
            ),
            lido_locator=w3.eth.contract(
                address=addresses.lido_locator,
                abi=contract_abis.lido_locator,
            ),
            staking_router=w3.eth.contract(
                address=addresses.staking_router,
                abi=contract_abis.staking_router,
            ),
            vebo=w3.eth.contract(
                address=addresses.vebo,
                abi=contract_abis.vebo,
            ),
        )

    @property
    def event_handlers(self) -> Mapping[str, EventHandler]:
        from sentinel.modules.curated.events import CURATED_EVENTS_TO_FOLLOW

        return CURATED_EVENTS_TO_FOLLOW

    async def _load_operator_names(self, block: int, count: int) -> None:
        names: dict[int, str | None] = {}
        for operator_id in range(count):
            try:
                metadata = await self.contracts.meta_registry.functions.getOperatorMetadata(
                    operator_id
                ).call(block_identifier=block)
                names[operator_id] = read_field(metadata, "name", 0) or None
            except Exception:
                logger.warning(
                    "Failed to fetch Curated node operator metadata",
                    extra={"node_operator_id": operator_id, "block": block},
                    exc_info=True,
                )
        self._node_operator_names = names
        self._metadata_positions.clear()

    async def update_operator_metadata(self, event: Event) -> None:
        if (
            not self._after_snapshot(event)
            or event.address.lower() != self.curated_addresses.meta_registry.lower()
        ):
            return
        operator_id = int(event.args["nodeOperatorId"])
        # A reconnect can replay part of a range that already updated the menu.
        position = (event.block, event.log_index)
        if position <= self._metadata_positions.get(operator_id, (-1, -1)):
            return
        self._node_operator_names[operator_id] = (
            read_field(event.args["metadata"], "name", 0) or None
        )
        self._metadata_positions[operator_id] = position

    def node_operator_name(self, operator_id: int) -> str | None:
        return self._node_operator_names.get(operator_id)

    def node_operator_options(self) -> tuple[NodeOperatorOption, ...]:
        return tuple(
            NodeOperatorOption(id=operator_id, label=self.node_operator_label(operator_id))
            for operator_id in range(self._operator_count)
        )

    def event_sources(self) -> tuple[EventSource, ...]:
        return (
            EventSource("module", self.addresses.module),
            EventSource("accounting", self.addresses.accounting),
            EventSource("exit_penalties", self.addresses.exit_penalties),
            EventSource(
                "fee_distributor",
                self.addresses.fee_distributor,
                DISTRIBUTION_REPORT_EVENTS,
            ),
            EventSource("vebo", self.addresses.vebo, frozenset({"ValidatorExitRequest"})),
            EventSource(
                "meta_registry",
                self.curated_addresses.meta_registry,
            ),
        )

    def topic_abis(self) -> tuple[list[dict], ...]:
        return (
            self.contract_abis.module,
            self.contract_abis.accounting,
            self.contract_abis.fee_distributor,
            self.contract_abis.exit_penalties,
            self.contract_abis.vebo,
            self.curated_contract_abis.meta_registry,
        )

    def build_event_messages(self):
        from sentinel.modules.curated.events import CuratedEventMessages

        return CuratedEventMessages(self)

    def event_aggregators(self):
        from sentinel.modules.aggregation import (
            BOND_CURVE_WEIGHT_SET,
            DistributionReportAggregator,
            GlobalEventAggregator,
            NODE_OPERATOR_EFFECTIVE_WEIGHT_CHANGED,
            AggregationGroups,
            OperatorGroupChangeAggregator,
            TopUpAllocationAggregator,
            node_operator_aggregators_from_event_handlers,
        )

        return (
            *node_operator_aggregators_from_event_handlers(self.event_handlers),
            DistributionReportAggregator(),
            OperatorGroupChangeAggregator(),
            GlobalEventAggregator(
                group=AggregationGroups.NODE_OPERATOR_EFFECTIVE_WEIGHT_CHANGES,
                event_names=frozenset({NODE_OPERATOR_EFFECTIVE_WEIGHT_CHANGED}),
            ),
            GlobalEventAggregator(
                group=AggregationGroups.BOND_CURVE_WEIGHT_CHANGES,
                event_names=frozenset({BOND_CURVE_WEIGHT_SET}),
            ),
            TopUpAllocationAggregator(),
        )
