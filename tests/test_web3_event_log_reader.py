import asyncio
from types import SimpleNamespace

import pytest
from sentinel.web3_event_log_reader import Web3EventLogReader


async def test_cancelled_replay_stops_its_rpc_call():
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def get_logs(_filter):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    w3 = SimpleNamespace(eth=SimpleNamespace(get_logs=get_logs))
    reader = Web3EventLogReader(w3, request_interval_seconds=None, stop_event=asyncio.Event())
    replay = asyncio.create_task(reader.get_logs(w3=w3, filter_params={}))
    await started.wait()

    replay.cancel()
    with pytest.raises(asyncio.CancelledError):
        await replay

    assert stopped.is_set()
