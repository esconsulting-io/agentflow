"""Canonical JSON-safe payloads for verified scope references and paths."""

from __future__ import annotations

from typing import TypedDict

from fastapi.encoders import jsonable_encoder

from agentflow_core.plugins.contracts import ScopePath, ScopeRef
from agentflow_core.utils.json_types import JsonObject


class ScopeRefPayload(TypedDict):
    """A verified scope reference as its camelCase wire object."""

    provider: str
    scopeType: str
    scopeId: str


def scope_ref_payload(ref: ScopeRef) -> ScopeRefPayload:
    return {
        "provider": ref.provider,
        "scopeType": ref.scope_type,
        "scopeId": ref.scope_id,
    }


def scope_path_payload(path: ScopePath | None) -> list[JsonObject]:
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


__all__ = ["ScopeRefPayload", "scope_path_payload", "scope_ref_payload"]
