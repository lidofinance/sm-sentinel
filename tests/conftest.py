"""Shared pytest configuration for the test suite."""

from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from dotenv import load_dotenv
from sentinel.app.chain_state import ChainState
from sentinel.app.chats import Subscriptions
from sentinel.app.contracts import CommunityContractAddresses, ContractABIs
from sentinel.app.database import RuntimeIdentity, SentinelDatabase
from sentinel.chain import SharedChainConnection
from sentinel.module_types import ModuleType
from sentinel.modules.base import BaseModuleAdapter

# Load local environment variables before tests run.
env_file = Path(".env")
if env_file.exists():
    load_dotenv(env_file, override=False)


@pytest.fixture
async def database_factory(tmp_path):
    databases = []

    async def create(path=None, identity=None, bot_id=123):
        database = SentinelDatabase(
            path or tmp_path / "sentinel.sqlite3",
            identity or RuntimeIdentity(1, "0x1234", ModuleType.COMMUNITY),
        )
        databases.append(database)
        await database.open(bot_id)
        return database

    yield create
    for database in databases:
        await database.close()


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "integration: mark tests that require a locally forked Anvil node",
    )


@pytest.fixture
def fake_contract_addresses():
    def _make(module_address: str = "0x0000000000000000000000000000000000000001"):
        return CommunityContractAddresses(
            module=module_address,
            accounting="0x0000000000000000000000000000000000000002",
            parameters_registry="0x0000000000000000000000000000000000000003",
            fee_distributor="0x0000000000000000000000000000000000000004",
            exit_penalties="0x0000000000000000000000000000000000000005",
            lido_locator="0x0000000000000000000000000000000000000006",
            staking_router="0x0000000000000000000000000000000000000007",
            vebo="0x0000000000000000000000000000000000000008",
            staking_module_id=3,
            module_type=ModuleType.COMMUNITY,
        )

    return _make


@pytest.fixture
def module_adapter_factory(fake_contract_addresses):
    def create(staking_module_id=3):
        return BaseModuleAdapter(
            addresses=replace(fake_contract_addresses(), staking_module_id=staking_module_id),
            contracts=MagicMock(),
            module_ui_url=None,
            contract_abis=MagicMock(spec=ContractABIs),
            chain=AsyncMock(spec=SharedChainConnection),
        )

    return create


@pytest.fixture
async def database(database_factory):
    return await database_factory()


@pytest.fixture
def subscriptions(database):
    return Subscriptions(database)


@pytest.fixture
def chain_state(database):
    return ChainState(database)
