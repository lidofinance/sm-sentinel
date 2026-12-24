import logging
from http import HTTPStatus

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import aiohttp

from sentinel.app.build_info import application_user_agent
from sentinel.metrics import DEFAULT_METRICS, HttpMetricsMiddleware
from sentinel.models import EventNotification

logger = logging.getLogger(__name__)

# ipfs.io and dweb.link reject backend clients with HTTP 429. Later gateways are fallbacks.
IPFS_GATEWAYS = ("https://ipfs.filebase.io", "https://gateway.pinata.cloud")

DistributionLogPayload = dict | list
DistributionLogFetcher = Callable[[str], Awaitable[DistributionLogPayload]]
DISTRIBUTION_REPORT_EVENTS = frozenset({"ModuleFeeDistributed", "DistributionLogUpdated"})


@dataclass(frozen=True, slots=True)
class DistributionStrikeSummary:
    all_operator_ids: set[str]
    strikes_per_operator: dict[str, list[tuple[str, int]]]


def distribution_report_rewards(event: EventNotification) -> int:
    for source_event in reversed(event.source_events):
        if source_event.event == "ModuleFeeDistributed":
            return int(source_event.args["shares"])
    raise ValueError("DistributionLogUpdated requires ModuleFeeDistributed in its block window")


async def default_distribution_log_fetcher(log_cid: str):
    timeout = aiohttp.ClientTimeout(total=30)
    async with aiohttp.ClientSession(
        timeout=timeout,
        headers={"User-Agent": application_user_agent()},
        middlewares=(HttpMetricsMiddleware(DEFAULT_METRICS.http),),
    ) as session:
        for gateway in IPFS_GATEWAYS:
            try:
                async with session.get(f"{gateway}/ipfs/{log_cid}") as response:
                    if response.status != HTTPStatus.OK:
                        raise aiohttp.ClientError(f"HTTP {response.status}")
                    return await response.json()
            except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
                logger.warning("IPFS gateway %s failed for %s: %r", gateway, log_cid, exc)
    raise aiohttp.ClientError(f"No IPFS gateway returned {log_cid}")


def validator_sort_key(validator_id: str) -> tuple[int, int | str]:
    validator_str = str(validator_id)
    if validator_str.isdigit():
        return 0, int(validator_str)
    return 1, validator_str


def _distribution_log_entries(payload: DistributionLogPayload) -> list[dict]:
    if isinstance(payload, list):
        return payload
    if "frames" in payload:
        return payload["frames"]
    return [payload]


def parse_distribution_log(payload: DistributionLogPayload) -> DistributionStrikeSummary:
    entries = _distribution_log_entries(payload)
    all_operator_ids: set[str] = set()
    strikes_per_operator: dict[str, list[tuple[str, int]]] = {}

    for entry in entries:
        operators = entry.get("operators", {}) or {}
        for operator_id, operator_data in operators.items():
            operator_id_str = str(operator_id)
            if not operator_id_str.isdecimal():
                raise ValueError(f"Invalid node operator ID in distribution log: {operator_id!r}")
            all_operator_ids.add(operator_id_str)

            validators = operator_data.get("validators", {}) or {}
            for validator_id, validator_data in validators.items():
                strikes = int(validator_data.get("strikes", 0))
                if strikes <= 0:
                    continue
                strikes_per_operator.setdefault(operator_id_str, []).append(
                    (str(validator_id), strikes)
                )

    return DistributionStrikeSummary(
        all_operator_ids=all_operator_ids,
        strikes_per_operator=strikes_per_operator,
    )
