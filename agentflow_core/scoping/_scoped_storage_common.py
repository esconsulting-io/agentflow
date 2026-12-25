"""Shared helpers for provider-scoped storage services."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
import copy
from typing import Any

from agentflow_core.database.connection import get_database
from agentflow_core.plugins.contracts import ScopeRef
from agentflow_core.utils.json_types import JsonObject
from agentflow_core.utils.validation import is_exact_str

DatabaseProvider = Callable[[], Awaitable[Any]]


async def default_database_provider() -> Any:
    return await get_database()


def validate_key(value: object, field_name: str, *, max_length: int = 64) -> str:
    key = validate_required_string(value, field_name, max_length=max_length)
    if key != key.lower():
        raise ValueError(f"{field_name} must be lowercase")
    return key


def validate_required_string(value: object, field_name: str, *, max_length: int = 255) -> str:
    if not is_exact_str(value):
        raise ValueError(f"{field_name} must be a non-empty string without surrounding whitespace")
    if len(value) > max_length:
        raise ValueError(f"{field_name} must be {max_length} characters or fewer")
    return value


def validate_optional_string(value: object, field_name: str, *, max_length: int = 255) -> str | None:
    if value is None:
        return None
    return validate_required_string(value, field_name, max_length=max_length)


def validate_json_object(value: object, field_name: str) -> JsonObject:
    if not isinstance(value, dict):
        raise ValueError(f"{field_name} must be a JSON object")
    return copy.deepcopy(value)


def validate_scope_ref(ref: ScopeRef) -> ScopeRef:
    return ScopeRef(
        provider=validate_key(ref.provider, "provider"),
        scope_type=validate_key(ref.scope_type, "scope_type"),
        scope_id=validate_required_string(ref.scope_id, "scope_id"),
    )


def validate_scope_path(*, provider: str, path: list[ScopeRef] | tuple[ScopeRef, ...]) -> tuple[ScopeRef, ...]:
    normalized_provider = validate_key(provider, "provider")
    normalized_path: list[ScopeRef] = []
    seen: set[tuple[str, str, str]] = set()

    for ref in path:
        normalized_ref = validate_scope_ref(ref)
        if normalized_ref.provider != normalized_provider:
            raise ValueError("path scope providers must match provider")
        key = (normalized_ref.provider, normalized_ref.scope_type, normalized_ref.scope_id)
        if key in seen:
            raise ValueError("path must not contain duplicate scope references")
        seen.add(key)
        normalized_path.append(normalized_ref)

    return tuple(normalized_path)


def validate_string_list(values: Sequence[object] | None, field_name: str) -> list[str]:
    if values is None:
        return []
    if isinstance(values, (str, bytes)):
        raise ValueError(f"{field_name} must be a sequence of strings")

    normalized_values: list[str] = []
    seen: set[str] = set()
    for value in values:
        normalized = validate_required_string(value, field_name)
        if normalized in seen:
            raise ValueError(f"{field_name} must not contain duplicates")
        seen.add(normalized)
        normalized_values.append(normalized)
    return normalized_values
