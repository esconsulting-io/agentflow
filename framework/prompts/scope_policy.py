"""Prompt-block ownership, independent of conversation/turn placement."""

from collections.abc import Mapping
from typing import Any

from pydantic import ValidationError

from framework.context.tool_context import get_auth_principal
from framework.knowledge.scope_policy import scope_refs_from_runtime_path
from framework.plugins.contracts import ScopeRef


def selected_block_owner(principal: Any = None) -> dict[str, str] | None:
    principal = principal if principal is not None else get_auth_principal()
    path = scope_refs_from_runtime_path(getattr(principal, "runtime_scope_path", ()))
    if getattr(principal, "runtime_scope_path", ()) and not path:
        raise ValueError("Prompt block creation requires a valid verified scope path")
    if not path or path[-1].scope_type in {"tenant", "product"}:
        return None
    return path[-1].model_dump()


def can_read_prompt_block(block: Mapping[str, Any], principal: Any = None) -> bool:
    owner = block.get("owner_scope")
    if owner is None:
        return True  # Rows without an owner scope are tenant-wide.
    try:
        ref = ScopeRef.model_validate(owner)
    except ValidationError:
        return False
    principal = principal if principal is not None else get_auth_principal()
    path = scope_refs_from_runtime_path(getattr(principal, "runtime_scope_path", ()))
    return ref in path


def can_manage_prompt_block(block: Mapping[str, Any], principal: Any = None) -> bool:
    principal = principal if principal is not None else get_auth_principal()
    if not can_read_prompt_block(block, principal):
        return False
    path = scope_refs_from_runtime_path(getattr(principal, "runtime_scope_path", ()))
    if getattr(principal, "runtime_scope_path", ()) and not path:
        return False
    if block.get("owner_scope") is None:
        return not path or path[-1].scope_type in {"tenant", "product"}
    return bool(path) and block["owner_scope"] == path[-1].model_dump()
