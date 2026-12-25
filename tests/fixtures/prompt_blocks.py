"""Prompt block rows for tests, with every field a real row carries."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from agentflow_core.database.base import PromptBlockData

_CREATED_AT = datetime(2026, 1, 1, tzinfo=timezone.utc)


def prompt_block_row(name: str, *, type: str = "static", **fields: Any) -> PromptBlockData:
    """A persisted prompt block row named ``name``; ``fields`` replace the defaults a new tenant row has."""
    defaults: dict[str, Any] = {
        "id": f"pb_{name}",
        "name": name,
        "description": "",
        "message": "system",
        "type": type,
        "mode": "cached",
        "scope": "conversation",
        "tags": [],
        "order": None,
        "ttl": None,
        "agents": [],
        "owner_agent_id": None,
        "owner_scope": None,
        "body": "body" if type == "static" else None,
        "previous": None,
        "available": True,
        "revision": 1,
        "created_by_user_id": None,
        "created_at": _CREATED_AT,
        "updated_at": _CREATED_AT,
    }
    return PromptBlockData(**{**defaults, **fields})
