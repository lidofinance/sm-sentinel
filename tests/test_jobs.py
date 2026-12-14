from datetime import UTC, datetime, time
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, Mock

import pytest
from hexbytes import HexBytes
from sentinel.app.chain_state import BufferedEvent
from sentinel.app.database_models import ChainStateRow
from sentinel.app.secrets import SecretBundle
from sentinel.config import Config
from sentinel.jobs import JobContext, latest_scheduled_for
from sentinel.models import Event, EventHandler
from sentinel.services.aggregation import EventProcessor
from sentinel.services.digest import DigestGroups

DIGEST_TIME = time(9, 0, tzinfo=UTC)
NOW = datetime(2026, 8, 8, 10, 0, tzinfo=UTC)
TEST_CONFIG = cast(Config, SimpleNamespace(deposit_digest_time=DIGEST_TIME))
DIGEST_NAMES = frozenset({DigestGroups.DEPOSITED_SIGNING_KEYS})


def test_job_context_rejects_registered_digest_without_job():
    with pytest.raises(RuntimeError, match="Digest jobs do not match registered digests"):
        JobContext(
            config=TEST_CONFIG,
            digest_names=frozenset({*DIGEST_NAMES, "unscheduled_digest"}),
        )


@pytest.mark.asyncio
async def test_scheduled_jobs_have_distinct_names(tmp_path: Path, chain_state):
    app = SimpleNamespace(
        runtime=SimpleNamespace(chain_state=chain_state),
        job_queue=SimpleNamespace(
            run_repeating=Mock(),
            run_daily=Mock(),
            run_once=Mock(),
        ),
    )
    job_context = JobContext(
        config=TEST_CONFIG,
        digest_names=DIGEST_NAMES,
        secret_bundle=SecretBundle(tmp_path / "secrets.env", 1),
        now=lambda: NOW,
    )

    await job_context.schedule(app)

    assert [call.kwargs["name"] for call in app.job_queue.run_repeating.call_args_list] == [
        "secret_rotation_check"
    ]
    app.job_queue.run_daily.assert_called_once()
    assert app.job_queue.run_daily.call_args.kwargs == {
        "name": "deposit_digest",
        "time": DIGEST_TIME,
    }
    app.job_queue.run_once.assert_not_called()
    async with chain_state.database.session() as session:
        assert (await session.get_one(ChainStateRow, 1)).digest_completed_at == datetime(
            2026, 8, 8, 9, tzinfo=UTC
        ).timestamp()


@pytest.mark.asyncio
async def test_scheduled_jobs_skip_recovery_for_completed_boundary(chain_state):
    await chain_state.complete_digest(
        [],
        datetime(2026, 8, 8, 9, 0, tzinfo=UTC),
    )
    app = SimpleNamespace(
        runtime=SimpleNamespace(chain_state=chain_state),
        job_queue=SimpleNamespace(
            run_repeating=Mock(),
            run_daily=Mock(),
            run_once=Mock(),
        ),
    )
    job_context = JobContext(
        config=TEST_CONFIG,
        digest_names=DIGEST_NAMES,
        now=lambda: NOW,
    )

    await job_context.schedule(app)

    app.job_queue.run_once.assert_not_called()


@pytest.mark.asyncio
async def test_scheduled_jobs_recover_pending_digest_without_completion_marker(chain_state):
    await chain_state.append(
        [
            BufferedEvent(
                Event(
                    event="DepositedSigningKeysCountChanged",
                    args={"nodeOperatorId": 42, "depositedKeysCount": 37},
                    block=123,
                    tx=HexBytes("0xdeadbeef"),
                    address="0x0000000000000000000000000000000000000000",
                    log_index=0,
                    transaction_index=0,
                ),
                DigestGroups.DEPOSITED_SIGNING_KEYS,
            )
        ]
    )
    app = SimpleNamespace(
        runtime=SimpleNamespace(chain_state=chain_state),
        job_queue=SimpleNamespace(
            run_repeating=Mock(),
            run_daily=Mock(),
            run_once=Mock(),
        ),
    )
    job_context = JobContext(
        config=TEST_CONFIG,
        digest_names=DIGEST_NAMES,
        now=lambda: NOW,
    )

    await job_context.schedule(app)

    assert app.job_queue.run_once.call_args.kwargs == {
        "name": "deposit_digest_recovery",
        "when": 0,
    }
    async with chain_state.database.session() as session:
        assert (await session.get_one(ChainStateRow, 1)).digest_completed_at is None


@pytest.mark.asyncio
async def test_scheduled_jobs_recover_missed_boundary(chain_state):
    await chain_state.complete_digest(
        [],
        datetime(2026, 8, 7, 9, 0, tzinfo=UTC),
    )
    app = SimpleNamespace(
        runtime=SimpleNamespace(chain_state=chain_state),
        job_queue=SimpleNamespace(
            run_repeating=Mock(),
            run_daily=Mock(),
            run_once=Mock(),
        ),
    )
    job_context = JobContext(
        config=TEST_CONFIG,
        digest_names=DIGEST_NAMES,
        now=lambda: NOW,
    )

    await job_context.schedule(app)

    assert app.job_queue.run_once.call_args.kwargs == {
        "name": "deposit_digest_recovery",
        "when": 0,
    }


@pytest.mark.asyncio
async def test_deposit_digest_job_flushes_through_processed_block(chain_state):
    await chain_state.checkpoint(123)
    await chain_state.complete_digest([], datetime(2026, 8, 7, 9, tzinfo=UTC))
    name = DigestGroups.DEPOSITED_SIGNING_KEYS
    processor = EventProcessor(
        state=chain_state,
        emit_notification=AsyncMock(),
        module_adapter=SimpleNamespace(
            event_handlers={
                "Deposit": EventHandler("Deposit", notification=AsyncMock(), digest_name=name)
            },
            event_aggregators=tuple,
        ),
    )
    supervisor = SimpleNamespace(
        wait_until_subscribed=AsyncMock(),
        flush_digest=AsyncMock(side_effect=processor.flush_digest),
    )
    context = SimpleNamespace(
        runtime=SimpleNamespace(module_supervisor=supervisor, chain_state=chain_state)
    )
    job_context = JobContext(config=TEST_CONFIG, digest_names=DIGEST_NAMES, now=lambda: NOW)
    assert await job_context._flush_deposit_digest(context)
    supervisor.flush_digest.assert_awaited_once_with(name, 123, datetime(2026, 8, 8, 9, tzinfo=UTC))
    await chain_state.database.close()
    await chain_state.database.open(123)
    assert await job_context._flush_deposit_digest(context)
    supervisor.flush_digest.assert_awaited_once()


def test_latest_scheduled_for_uses_calendar_boundary():
    assert latest_scheduled_for(
        datetime(2026, 8, 8, 8, 59, tzinfo=UTC),
        DIGEST_TIME,
    ) == datetime(2026, 8, 7, 9, 0, tzinfo=UTC)
    assert latest_scheduled_for(NOW, DIGEST_TIME) == datetime(2026, 8, 8, 9, 0, tzinfo=UTC)


@pytest.mark.asyncio
async def test_secret_rotation_job_stops_subscription_on_new_version(tmp_path: Path):
    secrets = tmp_path / "secrets.env"
    secrets.write_text("SECRET_VERSION=2\nTOKEN=new\n")
    supervisor = SimpleNamespace(
        request_shutdown=Mock(),
        raw_subscription=SimpleNamespace(stop=AsyncMock()),
    )
    job = SimpleNamespace(schedule_removal=Mock())
    context = SimpleNamespace(
        job=job,
        runtime=SimpleNamespace(module_supervisor=supervisor),
    )
    job_context = JobContext(
        config=TEST_CONFIG,
        digest_names=DIGEST_NAMES,
        secret_bundle=SecretBundle(secrets, 1),
    )

    assert await job_context._check_secret_rotation(context) is True
    job.schedule_removal.assert_called_once_with()
    supervisor.request_shutdown.assert_called_once_with()
    supervisor.raw_subscription.stop.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_secret_rotation_job_ignores_loaded_version(tmp_path: Path):
    secrets = tmp_path / "secrets.env"
    secrets.write_text("SECRET_VERSION=1\nTOKEN=current\n")
    supervisor = SimpleNamespace(
        request_shutdown=Mock(),
        raw_subscription=SimpleNamespace(stop=AsyncMock()),
    )
    context = SimpleNamespace(runtime=SimpleNamespace(module_supervisor=supervisor))
    job_context = JobContext(
        config=TEST_CONFIG,
        digest_names=DIGEST_NAMES,
        secret_bundle=SecretBundle(secrets, 1),
    )

    assert await job_context._check_secret_rotation(context) is True
    supervisor.request_shutdown.assert_not_called()
    supervisor.raw_subscription.stop.assert_not_awaited()
