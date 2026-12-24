"""Decoding of raw on-chain logs."""

import pytest
from eth_abi import encode
from eth_utils import event_abi_to_log_topic
from hexbytes import HexBytes
from web3 import AsyncWeb3

from sentinel.app.contracts import META_REGISTRY_ABI
from sentinel.rpc_provider import (
    FallbackAsyncWeb3,
    FallbackRequestProvider,
    FallbackSubscriptionProvider,
    RpcEndpointPool,
)
from sentinel.web3_events import decode_event


def _metadata_log(name: bytes) -> tuple[dict, dict]:
    """The registry stores operator names without checking that they are valid UTF-8."""
    abi = next(item for item in META_REGISTRY_ABI if item.get("name") == "OperatorMetadataSet")
    # `bytes` and `string` share one ABI encoding, so this builds the raw on-chain payload.
    data = encode(["(bytes,bytes,bool)"], [(name, b"Description", False)])
    return abi, {
        "address": "0x0000000000000000000000000000000000000001",
        "topics": [HexBytes(event_abi_to_log_topic(abi)), HexBytes((7).to_bytes(32, "big"))],
        "data": HexBytes(data),
        "blockNumber": 100,
        "blockHash": HexBytes(b"\x01" * 32),
        "transactionHash": HexBytes(b"\x02" * 32),
        "transactionIndex": 0,
        "logIndex": 0,
    }


@pytest.fixture(params=[FallbackRequestProvider, FallbackSubscriptionProvider])
def w3(request) -> AsyncWeb3:
    pool = RpcEndpointPool(("ws://rpc.invalid",))
    return FallbackAsyncWeb3(request.param(pool, role="test"))


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Оператор".encode(), "Оператор"),
        (b"Operator \xff", "Operator \\xff"),
        # A name cut in the middle of a multi-byte character.
        ("Оператор".encode()[:-1], "Операто\\xd1"),
    ],
    ids=["valid", "invalid-byte", "truncated-character"],
)
def test_operator_name_that_is_not_utf8_does_not_stop_ingestion(w3, raw, expected):
    event = decode_event(w3, *_metadata_log(raw))

    assert event.args["nodeOperatorId"] == 7
    assert event.args["metadata"]["name"] == expected
