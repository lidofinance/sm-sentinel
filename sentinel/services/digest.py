from collections.abc import Mapping

from sentinel.models import EventHandler


class DigestGroups:
    DEPOSITED_SIGNING_KEYS = "deposited_signing_keys"


def digest_by_event(handlers: Mapping[str, EventHandler]) -> dict[str, str]:
    groups: dict[str, str] = {}
    for handler in handlers.values():
        if handler.digest_name is None:
            continue
        if handler.digest_name in groups.values():
            raise RuntimeError(f"Digest {handler.digest_name!r} is assigned to multiple events")
        groups[handler.event] = handler.digest_name
    return groups
