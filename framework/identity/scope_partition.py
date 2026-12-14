"""Canonical encoding for scope partitions shared by identity and execution."""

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
        segment = [
            value
            for value in (provider, scope_type, scope_id)
            if isinstance(value, str) and value and value == value.strip()
        ]
        if len(segment) != 3:
            raise ValueError("Runtime scope path segments require canonical provider, scopeType, and scopeId strings.")
        segments.append(segment)
    canonical = {"path": segments, "tenant": tenant_name, "version": 1}
    digest = hashlib.sha256(canonical_payload_bytes(canonical)).hexdigest()
    return f"scope:v1:sha256:{digest}"


def canonical_payload_bytes(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
