from eth_utils import humanize_wei

from sentinel.models import Event, EventHandler, EventNotification
from sentinel.modules.base_events import BaseModule
from sentinel.modules.aggregation import AggregationGroups
from sentinel.modules.base import BaseModuleAdapter
from sentinel.modules.community.texts import (
    COMMUNITY_EVENT_DESCRIPTIONS,
    COMMUNITY_EVENT_MESSAGES,
    event_block_footer,
    event_block_footer_tx_only,
    event_transaction_footer,
    event_transaction_footer_tx_only,
)
from sentinel.services.digest import DigestGroups
from sentinel.modules.registry import RegisterEventHandler

COMMUNITY_EVENTS_TO_FOLLOW: dict[str, EventHandler] = {}
register_event = RegisterEventHandler(COMMUNITY_EVENTS_TO_FOLLOW)
register_event.state_only("NodeOperatorAdded", BaseModuleAdapter.update_operator_count)
register_event.state_only("Resumed", BaseModuleAdapter.discover_module_id)


def assert_event_mappings() -> None:
    register_event.validate(COMMUNITY_EVENT_MESSAGES, COMMUNITY_EVENT_DESCRIPTIONS)


class CommunityEventMessages(BaseModule):
    event_handlers = COMMUNITY_EVENTS_TO_FOLLOW
    event_messages = COMMUNITY_EVENT_MESSAGES

    async def event_footer(self, event: Event) -> str:
        tx_link = self.transaction_link(event)
        node_operator_id = event.args.get("nodeOperatorId")
        if node_operator_id is None:
            return event_transaction_footer_tx_only(tx_link).as_markdown()
        return event_transaction_footer(node_operator_id, tx_link).as_markdown()

    async def block_footer(self, event: EventNotification) -> str:
        start_block, end_block = self.notification_block_range(event)
        block_links = [(str(start_block), self.block_link(start_block))]
        if end_block != start_block:
            block_links.append((str(end_block), self.block_link(end_block)))
        node_operator_id = event.args.get("nodeOperatorId")
        if node_operator_id is None:
            return event_block_footer_tx_only(block_links).as_markdown()
        return event_block_footer(node_operator_id, block_links).as_markdown()

    @register_event("ValidatorExitDelayProcessed")
    async def validator_exit_delay_processed(self, event: EventNotification):
        template = self._require_message_template(event.event)
        key, key_url = self.validator_link(event.args["pubkey"])
        penalty = humanize_wei(event.args["delayFee"])
        return template(key, key_url, penalty) + await self.notification_footer(event)

    @register_event("TargetValidatorsCountChanged")
    async def target_validators_count_changed(self, event: EventNotification):
        node_operator_before = await self.module.functions.getNodeOperator(
            event.args["nodeOperatorId"]
        ).call(block_identifier=event.block - 1)
        node_operator = await self.module.functions.getNodeOperator(
            event.args["nodeOperatorId"]
        ).call(block_identifier=event.block)
        active_validators_count = node_operator.totalDepositedKeys - node_operator.totalExitedKeys

        template = self._require_message_template(event.event)
        return template(
            node_operator_before.targetLimitMode,
            node_operator_before.targetLimit,
            event.args["targetLimitMode"],
            event.args["targetValidatorsCount"],
            active_validators_count,
        ) + await self.notification_footer(event)


register_event(
    "DepositedSigningKeysCountChanged",
    digest_name=DigestGroups.DEPOSITED_SIGNING_KEYS,
)(CommunityEventMessages.deposited_signing_keys_count_changed)
register_event(
    "TotalSigningKeysCountChanged",
    aggregation_group=AggregationGroups.TOTAL_SIGNING_KEY_COUNTS,
)(CommunityEventMessages.total_signing_keys_count_changed)
register_event("VettedSigningKeysCountDecreased")(
    CommunityEventMessages.vetted_signing_keys_count_decreased
)
register_event("KeyRemovalChargeApplied")(CommunityEventMessages.key_removal_charge_applied)
# TODO: Re-enable after KeyAllocatedBalanceChanged notifications are batched.
register_event("KeyAllocatedBalanceChanged", notification_disabled=True)(
    CommunityEventMessages.key_allocated_balance_changed
)
register_event("BondCurveSet")(CommunityEventMessages.bond_curve_set)
register_event("NodeOperatorManagerAddressChangeProposed")(
    CommunityEventMessages.node_operator_manager_address_change_proposed
)
register_event("NodeOperatorManagerAddressChanged")(
    CommunityEventMessages.node_operator_manager_address_changed
)
register_event("NodeOperatorRewardAddressChangeProposed")(
    CommunityEventMessages.node_operator_reward_address_change_proposed
)
register_event("NodeOperatorRewardAddressChanged")(
    CommunityEventMessages.node_operator_reward_address_changed
)
register_event("CustomRewardsClaimerSet")(CommunityEventMessages.custom_rewards_claimer_set)
register_event("FeeSplitsSet")(CommunityEventMessages.fee_splits_set)
register_event("BondDebtIncreased")(CommunityEventMessages.bond_debt_increased)
register_event("BondDebtCovered")(CommunityEventMessages.bond_debt_covered)
register_event("BondLockRemoved")(CommunityEventMessages.bond_lock_removed)
register_event("GeneralDelayedPenaltyReported")(
    CommunityEventMessages.general_delayed_penalty_reported
)
register_event("GeneralDelayedPenaltySettled")(
    CommunityEventMessages.general_delayed_penalty_settled
)
register_event("GeneralDelayedPenaltyCancelled")(
    CommunityEventMessages.general_delayed_penalty_cancelled
)
register_event("GeneralDelayedPenaltyCompensated")(
    CommunityEventMessages.general_delayed_penalty_compensated
)
register_event("ValidatorSlashingReported")(CommunityEventMessages.validator_slashing_reported)
register_event(
    "ValidatorExitRequest",
    predicate=BaseModuleAdapter.staking_module_id_matches,
    aggregation_group=AggregationGroups.VALIDATOR_EXIT_REQUESTS,
)(CommunityEventMessages.validator_exit_request)
register_event("TriggeredExitFeeRecorded")(CommunityEventMessages.triggered_exit_fee_recorded)
register_event("StrikesPenaltyProcessed")(CommunityEventMessages.strikes_penalty_processed)
register_event(
    "ValidatorWithdrawn",
    aggregation_group=AggregationGroups.VALIDATOR_WITHDRAWALS,
)(CommunityEventMessages.validator_withdrawn)
register_event("DistributionLogUpdated")(CommunityEventMessages.distribution_log_updated)
