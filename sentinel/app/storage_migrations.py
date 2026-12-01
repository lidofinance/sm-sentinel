import logging

from sentinel.app.storage import AggregationWindowStore
from sentinel.modules.aggregation import AggregationWindow, TopUpAllocationAggregator

logger = logging.getLogger(__name__)

LEGACY_TOP_UP_ALLOCATION_GROUPS = frozenset(
    {"top_up_allocations_enabled", "top_up_allocations_disabled"}
)


def migrate_top_up_allocation_windows(store: AggregationWindowStore) -> None:
    windows = store.pending()
    legacy_windows = [
        window for window in windows if window.group in LEGACY_TOP_UP_ALLOCATION_GROUPS
    ]
    if not legacy_windows:
        return

    aggregator = TopUpAllocationAggregator()
    current_by_block = {
        window.start_block: window for window in windows if window.group == aggregator.group.name
    }
    merged_by_block: dict[int, AggregationWindow] = {}
    for window in legacy_windows:
        for event in window.events:
            merged = merged_by_block.get(event.block) or current_by_block.get(event.block)
            if merged is None:
                merged = aggregator.window_for(event)
            merged_by_block[event.block] = merged.with_event(event)

    for merged in merged_by_block.values():
        store.upsert_pending(merged)
    for window in legacy_windows:
        store.discard(window)
    logger.info(
        "Migrated legacy top-up allocation windows",
        extra={"window_count": len(merged_by_block)},
    )
