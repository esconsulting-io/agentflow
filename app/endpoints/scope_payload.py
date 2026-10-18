"""Canonical JSON-safe payloads for verified scope references and paths."""

from __future__ import annotations

from typing import Any

from fastapi.encoders import jsonable_encoder

from framework.plugins.contracts import ScopePath, ScopeRef


def scope_ref_payload(ref: ScopeRef) -> dict[str, Any]:
    return {
        "provider": ref.provider,
        "scopeType": ref.scope_type,
        "scopeId": ref.scope_id,
    }


def scope_path_payload(path: ScopePath | None) -> list[dict[str, Any]]:
    if path is None:
        return []
    return [
        jsonable_encoder(
            {
                **scope_ref_payload(segment.ref),
                "displayName": segment.display_name,
                "description": segment.description,
                "parent": scope_ref_payload(segment.parent_ref) if segment.parent_ref is not None else None,
                "metadata": dict(segment.metadata or {}),
            }
        )
        for segment in path.segments
    ]


__all__ = ["scope_path_payload", "scope_ref_payload"]
