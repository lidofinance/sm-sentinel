from dataclasses import fields, replace

from hexbytes import HexBytes
import pytest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from sentinel.app.contracts import (
    CONTRACT_ABIS_V3,
    CommunityContractAddresses,
    ContractAddresses,
    CuratedContractAddresses,
)
from sentinel.app.module_adapter import build_module_adapter_from_addresses
from sentinel.app.health import HealthState
from sentinel.chain import SharedChainConnection
from sentinel.models import Block, Event
from sentinel.module_types import ModuleType
from sentinel.modules.base import BaseModuleAdapter
from sentinel.modules.texts import BotTexts
from sentinel.services.aggregation import EventProcessor
from sentinel.modules.community.adapter import (
    CommunityModuleAdapter,
    CommunityModuleContracts,
)
from sentinel.modules.community.texts import CommunityTexts
from sentinel.modules.curated.adapter import (
    CuratedModuleAdapter,
    CuratedModuleContracts,
)
from sentinel.modules.curated.texts import CuratedTexts
from sentinel.modules.distribution import DISTRIBUTION_REPORT_EVENTS
from sentinel.rpc import Subscription
from sentinel.services.digest import DigestGroups
from sentinel.web3_events import build_event_bindings


class _FakeEth:
    async def get_block_number(self):
        return 100

    def contract(self, **kwargs):
        return kwargs


class _FakeW3:
    eth = _FakeEth()


class _FakeChain:
    def __init__(self):
        self.enter_count = 0
        self.exit_count = 0

    async def __aenter__(self):
        self.enter_count += 1
        return _FakeW3()

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        self.exit_count += 1


class _FakeCall:
    def __init__(self, value):
        self.value = value

    async def call(self, **kwargs):
        self.kwargs = kwargs
        return self.value


class _FakeModuleFunctions:
    def __init__(self, node_operator_count: int):
        self.node_operator_count_calls = 0
        self.count_call = _FakeCall(node_operator_count)

    def getNodeOperatorsCount(self):
        self.node_operator_count_calls += 1
        return self.count_call


class _FakeModuleContract:
    def __init__(self, node_operator_count: int):
        self.functions = _FakeModuleFunctions(node_operator_count)


class _FakeMetaRegistryFunctions:
    def __init__(self, names: dict[int, str | None]):
        self.names = names
        self.metadata_ids: list[int] = []
        self.calls = []

    def getOperatorMetadata(self, node_operator_id: int):
        self.metadata_ids.append(node_operator_id)
        call = _FakeCall(
            {
                "name": self.names.get(node_operator_id),
                "description": "",
                "ownerEditsRestricted": False,
            }
        )

        self.calls.append(call)
        return call


class _FakeMetaRegistry:
    def __init__(self, names: dict[int, str | None]):
        self.functions = _FakeMetaRegistryFunctions(names)


def _dummy_addresses(module_type: ModuleType) -> ContractAddresses:
    common_kwargs = {
        "module": "0x0000000000000000000000000000000000000001",
        "accounting": "0x0000000000000000000000000000000000000002",
        "parameters_registry": "0x0000000000000000000000000000000000000003",
        "fee_distributor": "0x0000000000000000000000000000000000000004",
        "exit_penalties": "0x0000000000000000000000000000000000000005",
        "lido_locator": "0x0000000000000000000000000000000000000006",
        "staking_router": "0x0000000000000000000000000000000000000007",
        "vebo": "0x0000000000000000000000000000000000000008",
        "staking_module_id": 1,
        "module_type": module_type,
    }
    if module_type == ModuleType.CURATED:
        return CuratedContractAddresses(
            **common_kwargs,
            meta_registry="0x0000000000000000000000000000000000000009",
        )
    return CommunityContractAddresses(**common_kwargs)


def _dummy_contracts() -> CommunityModuleContracts:
    return CommunityModuleContracts(
        module=object(),
        accounting=object(),
        parameters_registry=object(),
        fee_distributor=object(),
        exit_penalties=object(),
        lido_locator=object(),
        staking_router=object(),
        vebo=object(),
    )


def _dummy_chain() -> SharedChainConnection:
    return SharedChainConnection(_FakeW3())


def test_community_module_adapter_instantiation():
    addresses = _dummy_addresses(ModuleType.COMMUNITY)
    assert isinstance(addresses, CommunityContractAddresses)
    contracts = _dummy_contracts()
    result = CommunityModuleAdapter(
        addresses=addresses,
        contracts=contracts,
        contract_abis=CONTRACT_ABIS_V3,
        module_ui_url=None,
        chain=_dummy_chain(),
    )
    assert result.module_type == ModuleType.COMMUNITY
    assert {name for name, handler in result.event_handlers.items() if handler.update_state} == {
        "NodeOperatorAdded",
        "Resumed",
    }
    fee_distributor_source = next(
        source for source in result.event_sources() if source.name == "fee_distributor"
    )
    assert fee_distributor_source.event_names == DISTRIBUTION_REPORT_EVENTS


def test_curated_module_adapter_instantiation():
    addresses = _dummy_addresses(ModuleType.CURATED)
    assert isinstance(addresses, CuratedContractAddresses)
    contracts = CuratedModuleContracts(
        module=object(),
        accounting=object(),
        parameters_registry=object(),
        fee_distributor=object(),
        exit_penalties=object(),
        meta_registry=object(),
        lido_locator=object(),
        staking_router=object(),
        vebo=object(),
    )
    result = CuratedModuleAdapter(
        addresses=addresses,
        contracts=contracts,
        contract_abis=CuratedModuleAdapter.contract_abis_for(addresses),
        module_ui_url=None,
        chain=_dummy_chain(),
    )
    assert result.module_type == ModuleType.CURATED
    assert not hasattr(result, "csm_version")
    assert "DepositedSigningKeysCountChanged" in result.catalog_events()
    assert "OperatorGroupCreated" in result.catalog_events()
    assert "Resumed" not in result.catalog_events()
    assert "Initialized" not in result.catalog_events()
    assert "KeyAllocatedBalanceChanged" not in result.catalog_events()
    assert {name for name, handler in result.event_handlers.items() if handler.update_state} == {
        "NodeOperatorAdded",
        "OperatorMetadataSet",
        "Resumed",
    }
    fee_distributor_source = next(
        source for source in result.event_sources() if source.name == "fee_distributor"
    )
    assert fee_distributor_source.event_names == DISTRIBUTION_REPORT_EVENTS


def test_curated_module_adapter_batches_top_up_allocation_events_per_block():
    addresses = _dummy_addresses(ModuleType.CURATED)
    assert isinstance(addresses, CuratedContractAddresses)
    result = build_module_adapter_from_addresses(
        addresses,
        _FakeW3(),
        module_ui_url=None,
        chain=_dummy_chain(),
    )
    event_names = {"TopUpAllocationEnabled", "TopUpAllocationDisabled"}
    module_abi_events = {
        entry["name"] for entry in result.contract_abis.module if entry["type"] == "event"
    }
    assert event_names <= module_abi_events
    assert event_names <= result.catalog_events()

    aggregators = {
        event_name: aggregator
        for aggregator in result.event_aggregators()
        for event_name in aggregator.event_names
    }
    aggregator = aggregators["TopUpAllocationEnabled"]
    assert aggregators["TopUpAllocationDisabled"] is aggregator
    events = [
        Event(
            event="TopUpAllocationEnabled",
            args={"nodeOperatorId": node_operator_id},
            block=123,
            tx=HexBytes("0xdeadbeef"),
            address=addresses.module,
            log_index=node_operator_id + 1,
            transaction_index=0,
        )
        for node_operator_id in range(3)
    ]
    [upgrade_notification] = aggregator.aggregate(reversed(events))
    assert upgrade_notification.source_events == tuple(events)

    disabled_before = replace(events[1], event="TopUpAllocationDisabled", log_index=0)
    disabled_after = replace(
        events[0], event="TopUpAllocationDisabled", log_index=10, transaction_index=1
    )
    assert aggregator.window_for(disabled_after) == aggregator.window_for(events[0])

    notifications = aggregator.aggregate([disabled_after, *reversed(events), disabled_before])
    assert {notice.event: notice.source_events for notice in notifications} == {
        "TopUpAllocationEnabled": (events[1], events[2]),
        "TopUpAllocationDisabled": (disabled_after,),
    }


@pytest.mark.parametrize("module_type", [ModuleType.COMMUNITY, ModuleType.CURATED])
def test_subscription_includes_state_and_distribution_inputs_but_skips_disabled_events(module_type):
    adapter = build_module_adapter_from_addresses(
        _dummy_addresses(module_type), _FakeW3(), module_ui_url=None, chain=_dummy_chain()
    )
    bindings = build_event_bindings(adapter)
    subscribed = {abi["name"] for abi in bindings.abi_by_topics.values()}
    assert subscribed == adapter.catalog_events() | {
        "NodeOperatorAdded",
        "Resumed",
        "ModuleFeeDistributed",
    }
    assert "KeyAllocatedBalanceChanged" not in subscribed


def test_build_curated_module_adapter_uses_curated_module_abi():
    addresses = _dummy_addresses(ModuleType.CURATED)
    assert isinstance(addresses, CuratedContractAddresses)
    result = build_module_adapter_from_addresses(
        addresses,
        _FakeW3(),
        module_ui_url=None,
        chain=_dummy_chain(),
    )

    assert result.module_type == ModuleType.CURATED
    assert result.contract_abis.module is CuratedModuleAdapter.contract_abis_for(addresses).module


def _unregistered_adapter(module_type: ModuleType) -> tuple[BaseModuleAdapter, _FakeCall]:
    addresses = replace(_dummy_addresses(module_type), staking_module_id=None)
    adapter = build_module_adapter_from_addresses(addresses, _FakeW3(), None, _FakeChain())
    registration = _FakeCall([(5, addresses.module)])
    router = SimpleNamespace(functions=SimpleNamespace(getStakingModules=lambda: registration))
    adapter.contracts = replace(adapter.contracts, staking_router=router)
    return adapter, registration


@pytest.mark.parametrize("module_type", [ModuleType.COMMUNITY, ModuleType.CURATED])
async def test_resumed_discovers_module_id_once_without_notifying(module_type, chain_state):
    adapter, registration = _unregistered_adapter(module_type)
    addresses = adapter.addresses
    resumed = Event("Resumed", {}, 123, HexBytes("0x01"), addresses.module, 0, 0)
    sink = AsyncMock()
    processor = EventProcessor(state=chain_state, module_adapter=adapter, emit_notification=sink)

    assert "Resumed" not in adapter.catalog_events()
    await processor.handle_events([replace(resumed, address=addresses.accounting)])
    assert adapter.staking_module_id is None

    await processor.handle_events([resumed, replace(resumed, block=124)])
    assert adapter.staking_module_id == 5
    assert registration.kwargs == {"block_identifier": 123}
    assert chain_state.pending_windows == 0
    sink.assert_not_awaited()


@pytest.mark.parametrize("module_type", [ModuleType.COMMUNITY, ModuleType.CURATED])
@pytest.mark.parametrize("stream", ["replay", "buffered_live"])
async def test_exit_requests_use_module_id_at_dispatch_in_log_order(
    module_type, stream, chain_state, monkeypatch, caplog
):
    caplog.set_level("INFO", logger="sentinel.services.aggregation")
    adapter, registration = _unregistered_adapter(module_type)
    addresses = adapter.addresses
    sink = AsyncMock()
    processor = EventProcessor(state=chain_state, module_adapter=adapter, emit_notification=sink)
    monkeypatch.setattr(
        "sentinel.rpc.get_config",
        lambda: SimpleNamespace(block_batch_size=100, process_blocks_requests_per_second=None),
    )
    w3 = SimpleNamespace(
        provider=SimpleNamespace(is_connected=AsyncMock(return_value=True)), eth=SimpleNamespace()
    )
    raw = Subscription(w3, health=HealthState(), module_adapter=adapter)
    raw.add_event_consumer(processor)
    raw.add_block_consumer(processor)

    def request(index, module_id):
        return Event(
            "ValidatorExitRequest",
            {"stakingModuleId": module_id, "nodeOperatorId": 42},
            101,
            HexBytes("0x01"),
            addresses.vebo,
            index,
            0,
        )

    resumed = Event("Resumed", {}, 101, HexBytes("0x01"), addresses.module, 1, 0)
    expected = request(3, 5)
    events = [request(0, 5), resumed, request(2, 6), expected]
    topics = {abi["name"]: topic for topic, abi in raw._abi_by_topics.items()}
    logs = [{"topics": [topics[event.event]], "event": event} for event in events]

    def decode(_w3, _abi, log):
        return log["event"]

    if stream == "replay":
        monkeypatch.setattr("sentinel.web3_event_log_reader.decode_event", decode)

        async def get_logs(params):
            return [log for log in logs if log["event"].address == params["address"]]

        w3.eth.get_logs = get_logs
        await raw.replay_blocks(101, 101)
    else:
        monkeypatch.setattr("sentinel.rpc.decode_event", decode)
        raw.buffer_live()
        for log in reversed(logs):
            await raw._handle_event_log_subscription(SimpleNamespace(result=log))
        await raw._emit_subscription_block(Block(101))
        await raw.resume_live()

    assert registration.kwargs == {"block_identifier": 101}
    exits = [
        call.args[0].source_events
        for call in sink.await_args_list
        if call.args[0].event == "ValidatorExitRequest"
    ]
    assert exits == [(expected,)]
    assert [
        record.log_index
        for record in caplog.records
        if getattr(record, "event_name", None) == "ValidatorExitRequest"
    ] == [expected.log_index]
    assert chain_state.pending_windows == 0


def test_adapter_build_event_list_text_filters_catalog_events():
    class LimitedAdapter(BaseModuleAdapter):
        module_type = ModuleType.COMMUNITY
        texts = CommunityTexts

        def catalog_events(self) -> set[str]:
            return {"BondCurveSet"}

    addresses = _dummy_addresses(ModuleType.COMMUNITY)
    assert isinstance(addresses, CommunityContractAddresses)
    contracts = _dummy_contracts()
    limited = LimitedAdapter(
        addresses=addresses,
        contracts=contracts,
        contract_abis=CONTRACT_ABIS_V3,
        module_ui_url="https://example.invalid",
        chain=_dummy_chain(),
    )

    text = limited.build_event_list_text()
    assert "Node Operator type changed" in text
    assert "Keys were deposited" not in text


def test_community_module_adapter_uses_v3_catalog_and_abis():
    addresses = _dummy_addresses(ModuleType.COMMUNITY)
    assert isinstance(addresses, CommunityContractAddresses)
    contracts = _dummy_contracts()
    adapter = CommunityModuleAdapter(
        addresses=addresses,
        contracts=contracts,
        contract_abis=CommunityModuleAdapter.contract_abis_for(addresses),
        module_ui_url=None,
        chain=_dummy_chain(),
    )

    assert adapter.contract_abis is CONTRACT_ABIS_V3
    assert "GeneralDelayedPenaltyReported" in adapter.catalog_events()
    assert "ValidatorWithdrawn" in adapter.catalog_events()
    assert "Initialized" not in adapter.catalog_events()
    assert "ELRewardsStealingPenaltyReported" not in adapter.catalog_events()
    assert "WithdrawalSubmitted" not in adapter.catalog_events()

    new_v3_events = {
        "ValidatorSlashingReported",
        "BondDebtIncreased",
        "BondDebtCovered",
        "CustomRewardsClaimerSet",
        "FeeSplitsSet",
        "BondLockRemoved",
    }
    assert new_v3_events.issubset(adapter.catalog_events())
    assert "KeyAllocatedBalanceChanged" not in adapter.catalog_events()


@pytest.mark.asyncio
async def test_community_module_adapter_validates_operator_ids():
    addresses = _dummy_addresses(ModuleType.COMMUNITY)
    assert isinstance(addresses, CommunityContractAddresses)
    chain = _FakeChain()
    contracts = _dummy_contracts()
    contracts = replace(
        contracts,
        module=_FakeModuleContract(node_operator_count=3),
    )
    adapter = CommunityModuleAdapter(
        addresses=addresses,
        contracts=contracts,
        contract_abis=CONTRACT_ABIS_V3,
        module_ui_url=None,
        chain=chain,
    )

    await adapter.warm_up()
    assert adapter.is_valid_operator_id(0)
    assert adapter.is_valid_operator_id(2)
    assert not adapter.is_valid_operator_id(3)
    assert not adapter.is_valid_operator_id(-1)
    assert chain.enter_count == 1
    assert chain.exit_count == 1


def _curated_adapter(module_contract, meta_registry, chain):
    addresses = _dummy_addresses(ModuleType.CURATED)
    assert isinstance(addresses, CuratedContractAddresses)
    return CuratedModuleAdapter(
        addresses=addresses,
        contracts=CuratedModuleContracts(
            module=module_contract,
            accounting=object(),
            parameters_registry=object(),
            fee_distributor=object(),
            exit_penalties=object(),
            meta_registry=meta_registry,
            lido_locator=object(),
            staking_router=object(),
            vebo=object(),
        ),
        contract_abis=CuratedModuleAdapter.contract_abis_for(addresses),
        module_ui_url=None,
        chain=chain,
    )


async def test_curated_module_adapter_validates_operator_ids():
    chain = _FakeChain()
    adapter = _curated_adapter(_FakeModuleContract(3), _FakeMetaRegistry({}), chain)
    await adapter.warm_up()
    assert adapter.is_valid_operator_id(0)
    assert adapter.is_valid_operator_id(2)
    assert not adapter.is_valid_operator_id(3)
    assert not adapter.is_valid_operator_id(-1)
    assert chain.enter_count == 1
    assert chain.exit_count == 1


@pytest.mark.asyncio
async def test_curated_module_adapter_lists_labeled_node_operator_options_from_cache():
    chain = _FakeChain()
    meta_registry = _FakeMetaRegistry({0: "Operator Zero", 1: None, 2: "Operator Two"})
    module_contract = _FakeModuleContract(node_operator_count=3)
    adapter = _curated_adapter(module_contract, meta_registry, chain)
    await adapter.warm_up()
    options = adapter.node_operator_options()
    label = adapter.node_operator_label(2)
    options_again = adapter.node_operator_options()

    assert [(option.id, option.label) for option in options] == [
        (0, "#0 - Operator Zero"),
        (1, "#1"),
        (2, "#2 - Operator Two"),
    ]
    assert options_again == options
    assert label == "#2 - Operator Two"
    assert adapter.node_operator_name(2) == "Operator Two"
    assert adapter.node_operator_name(1) is None
    assert adapter.node_operator_name(3) is None
    assert meta_registry.functions.metadata_ids == [0, 1, 2]
    assert module_contract.functions.node_operator_count_calls == 1
    assert chain.enter_count == chain.exit_count == 1
    assert adapter.operator_snapshot_block == 100
    assert module_contract.functions.count_call.kwargs == {"block_identifier": 100}
    assert [call.kwargs for call in meta_registry.functions.calls] == [
        {"block_identifier": 100}
    ] * 3


async def test_unavailable_name_keeps_operator_selectable_without_rpc_retries():
    class PartialRegistry(_FakeMetaRegistryFunctions):
        def getOperatorMetadata(self, node_operator_id):
            if node_operator_id == 0:
                raise RuntimeError("unavailable")
            return super().getOperatorMetadata(node_operator_id)

    chain = _FakeChain()
    registry = SimpleNamespace(functions=PartialRegistry({1: "One"}))
    adapter = _curated_adapter(_FakeModuleContract(2), registry, chain)
    await adapter.warm_up()
    assert [op.label for op in adapter.node_operator_options()] == ["#0", "#1 - One"]
    assert adapter.is_valid_operator_id(0)
    assert adapter.node_operator_label(0) == "#0"
    assert chain.enter_count == 1


async def test_replay_and_new_metadata_update_only_the_current_operator_directory(chain_state):
    module_contract = _FakeModuleContract(node_operator_count=1)
    meta_registry = _FakeMetaRegistry({0: "Old Name"})
    adapter = _curated_adapter(module_contract, meta_registry, _FakeChain())
    addresses = adapter.curated_addresses
    sink = AsyncMock()
    processor = EventProcessor(state=chain_state, module_adapter=adapter, emit_notification=sink)
    await adapter.warm_up()

    def metadata(block, name, operator=0, index=0):
        return Event(
            "OperatorMetadataSet",
            {"nodeOperatorId": operator, "metadata": {"name": name}},
            block,
            HexBytes("0xdeadbeef"),
            addresses.meta_registry,
            index,
            0,
        )

    added = Event(
        "NodeOperatorAdded", {"nodeOperatorId": 1}, 101, HexBytes("0x01"), addresses.module, 1, 0
    )
    await processor.handle_events([metadata(99, "Historical")])
    await processor.handle_events([metadata(100, "Same block")])
    await processor.handle_events([replace(added, block=100)])
    assert [call.args[0].event for call in sink.await_args_list] == [
        "OperatorMetadataSet",
        "OperatorMetadataSet",
    ]
    assert adapter.node_operator_name(0) == "Old Name"
    assert not adapter.is_valid_operator_id(1)
    await processor.handle_events([added])
    assert adapter.is_valid_operator_id(1)
    assert adapter.node_operator_label(1) == "#1"
    await processor.handle_events([metadata(101, "New Operator", operator=1, index=2)])
    await processor.handle_events([metadata(102, "First")])
    await processor.handle_events([metadata(102, "New Name", index=2)])
    await processor.handle_events([metadata(102, "First")])
    await processor.handle_events([metadata(101, "Older")])
    assert [opt.label for opt in adapter.node_operator_options()] == [
        "#0 - New Name",
        "#1 - New Operator",
    ]
    await processor.handle_events([metadata(103, "")])
    assert adapter.node_operator_label(0) == "#0"
    assert meta_registry.functions.metadata_ids == [0]
    assert module_contract.functions.node_operator_count_calls == 1


async def test_snapshot_gap_applies_metadata_without_sending_or_buffering(chain_state):
    adapter = _curated_adapter(_FakeModuleContract(1), _FakeMetaRegistry({0: "Old"}), _FakeChain())
    await adapter.warm_up()
    sink = AsyncMock()
    processor = EventProcessor(state=chain_state, module_adapter=adapter, emit_notification=sink)
    metadata = Event(
        "OperatorMetadataSet",
        {"nodeOperatorId": 0, "metadata": {"name": "Fresh"}},
        101,
        HexBytes("0x01"),
        adapter.curated_addresses.meta_registry,
        0,
        0,
    )
    deposit = replace(
        metadata,
        event="DepositedSigningKeysCountChanged",
        address=adapter.addresses.module,
        log_index=1,
    )
    keys = replace(deposit, event="TotalSigningKeysCountChanged", log_index=2)
    fee = replace(
        deposit,
        event="ModuleFeeDistributed",
        address=adapter.addresses.fee_distributor,
        log_index=3,
    )
    await processor.handle_events([metadata, deposit, keys, fee], state_only=True)

    assert adapter.node_operator_name(0) == "Fresh"
    assert chain_state.processed_block is None
    assert chain_state.pending_windows == 0
    assert (await chain_state.digest(DigestGroups.DEPOSITED_SIGNING_KEYS, 101))[0] == ()
    sink.assert_not_awaited()


def test_bot_text_instances_define_common_texts():
    assert isinstance(CommunityTexts, BotTexts)
    assert isinstance(CuratedTexts, BotTexts)
    assert all(getattr(CommunityTexts, field.name) is not None for field in fields(BotTexts))
    assert all(getattr(CuratedTexts, field.name) is not None for field in fields(BotTexts))
