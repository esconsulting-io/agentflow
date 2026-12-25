"""Stable storage keys for runtime scope partitions and policy snapshots."""

import hashlib
from typing import Any

from agentflow_core.identity.scope_partition import canonical_payload_bytes, canonical_scope_partition

# The extension snapshot verifier imports the partition function here.
__all__ = ["canonical_scope_partition", "policy_digest", "resource_keys_for_payload"]


def policy_digest(payload: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_payload_bytes(payload)).hexdigest()


def resource_keys_for_payload(payload: dict[str, Any]) -> list[str]:
    detail = payload.get("effectiveConfigDetail")
    decisions = detail.get("resourceDecisions") if isinstance(detail, dict) else None
    if not isinstance(decisions, list):
        return []
    keys = {
        f"{item.get('resource_type')}:{item.get('resource_id')}"
        for item in decisions
        if isinstance(item, dict) and item.get("resource_type") and item.get("resource_id")
    }
    return sorted(keys)
