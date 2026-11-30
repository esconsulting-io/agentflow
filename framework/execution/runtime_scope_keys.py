"""Stable storage keys for runtime scope partitions and policy snapshots."""

import hashlib
import json
from typing import Any


def canonical_scope_partition(tenant_name: str, scope_path: list[dict[str, Any]]) -> str:
    """Return a versioned collision-resistant key for an exact canonical scope path."""
    if not isinstance(tenant_name, str) or not tenant_name or tenant_name != tenant_name.strip():
        raise ValueError("Runtime scope partition requires a canonical tenant name.")
    segments: list[list[str]] = []
    for raw in scope_path:
        if not isinstance(raw, dict):
            raise ValueError("Runtime scope path segments must be objects.")
        provider = raw.get("provider")
        scope_type = raw.get("scopeType")
        scope_id = raw.get("scopeId")
        if any(
            not isinstance(value, str) or not value or value != value.strip()
            for value in (provider, scope_type, scope_id)
        ):
            raise ValueError("Runtime scope path segments require canonical provider, scopeType, and scopeId strings.")
        segments.append([provider, scope_type, scope_id])
    canonical = {"path": segments, "tenant": tenant_name, "version": 1}
    digest = hashlib.sha256(_canonical_payload_bytes(canonical)).hexdigest()
    return f"scope:v1:sha256:{digest}"


def _canonical_payload_bytes(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def policy_digest(payload: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical_payload_bytes(payload)).hexdigest()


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
