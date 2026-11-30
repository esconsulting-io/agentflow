"""Reusable Agent Request option models shared by endpoints and tools."""

from __future__ import annotations

import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

AGENT_REQUEST_ID_LIST_MAX_ITEMS = 50
AGENT_REQUEST_ARTIFACT_TYPES_MAX_ITEMS = 1000
AGENT_REQUEST_SELECTED_TOOLS_MAX_ITEMS = 1000
AGENT_REQUEST_TOOL_APPROVAL_POLICIES_MAX_BYTES = 20_000
AGENT_REQUEST_FIELD_MAX_CHARS = 255
AGENT_REQUEST_MESSAGE_MAX_CHARS = 32_000
SELECTED_TOOLS_FIELD_DESCRIPTION = (
    "Run-scoped callable selection. Omit or set null to use the agent's full runtime catalog of registered tools and "
    "related sub-agents; pass an empty list to disable every callable for this run; "
    "pass a non-empty list of exact callable names or IDs to request that catalog subset. Selecting planning also "
    "includes its update_artifact lifecycle companion when visible for the run. Unknown or catalog-absent entries are "
    "rejected; context-limited callables remain subject to runtime visibility."
)


def validate_optional_id_list(
    value: list[str] | None,
    field_name: str,
    *,
    max_items: int = AGENT_REQUEST_ID_LIST_MAX_ITEMS,
) -> list[str] | None:
    if value is None:
        return None
    if len(value) > max_items:
        raise ValueError(f"'{field_name}' cannot contain more than {max_items} entries")
    validated: list[str] = []
    for raw in value:
        if not isinstance(raw, str):
            raise ValueError(f"'{field_name}' entries must be strings")
        if not raw:
            raise ValueError(f"'{field_name}' cannot contain empty values")
        if raw != raw.strip():
            raise ValueError(f"'{field_name}' entries cannot include leading or trailing whitespace")
        if len(raw) > AGENT_REQUEST_FIELD_MAX_CHARS:
            raise ValueError(f"'{field_name}' entries cannot exceed {AGENT_REQUEST_FIELD_MAX_CHARS} characters")
        validated.append(raw)
    return validated


def validate_selected_tools(value: list[str] | None, field_name: str = "selected_tools") -> list[str] | None:
    """Validate the exact three-state per-run tool-selection contract."""
    if value is not None and not isinstance(value, list):
        raise ValueError(f"'{field_name}' must be a list")
    selected_tools = validate_optional_id_list(
        value,
        field_name,
        max_items=AGENT_REQUEST_SELECTED_TOOLS_MAX_ITEMS,
    )
    if selected_tools is None:
        return None
    seen: set[str] = set()
    for tool_name in selected_tools:
        if tool_name in seen:
            raise ValueError(f"'{field_name}' contains duplicate value {tool_name!r}")
        seen.add(tool_name)
    return selected_tools


def validate_exact_non_empty_string(value: str | None, field_name: str, *, required: bool) -> str | None:
    if value is None:
        if required:
            raise ValueError(f"'{field_name}' is required")
        return None
    if not isinstance(value, str):
        raise ValueError(f"'{field_name}' must be a string")
    if not value:
        raise ValueError(f"'{field_name}' cannot be empty")
    if value != value.strip():
        raise ValueError(f"'{field_name}' cannot include leading or trailing whitespace")
    return value


class ToolApprovalPolicyBucket(BaseModel):
    """Named tool bucket for run-scoped approval overrides."""

    model_config = ConfigDict(extra="forbid")

    tool_names: list[str]

    @field_validator("tool_names")
    @classmethod
    def validate_tool_names(cls, value: list[str]) -> list[str]:
        tool_names = validate_optional_id_list(
            value,
            "tool_approval_policies.tool_names",
            max_items=AGENT_REQUEST_SELECTED_TOOLS_MAX_ITEMS,
        )
        if not tool_names:
            raise ValueError("'tool_approval_policies.tool_names' cannot be empty")
        return tool_names


class ToolApprovalPolicies(BaseModel):
    """Run-scoped tool approval overrides."""

    model_config = ConfigDict(extra="forbid")

    always: ToolApprovalPolicyBucket | None = None
    never: ToolApprovalPolicyBucket | None = None

    @model_validator(mode="after")
    def validate_no_conflicts(self) -> ToolApprovalPolicies:
        if self.always is None and self.never is None:
            raise ValueError("'tool_approval_policies' must include 'always' or 'never'")
        always = set(self.always.tool_names if self.always else [])
        never = set(self.never.tool_names if self.never else [])
        conflict = always & never
        if conflict:
            raise ValueError(f"'tool_approval_policies' has conflicting tool names: {sorted(conflict)}")
        return self


ToolApprovalPoliciesRequest = Literal["always", "never"] | ToolApprovalPolicies


def _tool_approval_policy_names(policy: ToolApprovalPoliciesRequest | None) -> set[str]:
    if policy is None or isinstance(policy, str):
        return set()
    names: set[str] = set()
    if policy.always is not None:
        names.update(policy.always.tool_names)
    if policy.never is not None:
        names.update(policy.never.tool_names)
    return names


def validate_tool_approval_policy_selection(
    *,
    selected_tools: list[str] | None,
    tool_approval_policies: ToolApprovalPoliciesRequest | None,
) -> None:
    if selected_tools is None:
        return
    # selected_tools may contain tool IDs or runtime tool names. Catalog-aware
    # resolution happens later in execution; this model can only prove the
    # empty-list case.
    if selected_tools:
        return
    disabled_names = sorted(_tool_approval_policy_names(tool_approval_policies))
    if disabled_names:
        raise ValueError(
            f"'tool_approval_policies' names tools that are not enabled by 'selected_tools': {disabled_names}"
        )


def validate_tool_approval_policy_size(
    value: ToolApprovalPoliciesRequest | None,
) -> ToolApprovalPoliciesRequest | None:
    if value is None:
        return None
    encoded = json.dumps(
        value if isinstance(value, str) else value.model_dump(exclude_none=True),
        ensure_ascii=False,
        separators=(",", ":"),
    )
    if len(encoded.encode("utf-8")) > AGENT_REQUEST_TOOL_APPROVAL_POLICIES_MAX_BYTES:
        raise ValueError(
            f"'tool_approval_policies' cannot exceed {AGENT_REQUEST_TOOL_APPROVAL_POLICIES_MAX_BYTES} bytes"
        )
    return value


__all__ = [
    "AGENT_REQUEST_SELECTED_TOOLS_MAX_ITEMS",
    "SELECTED_TOOLS_FIELD_DESCRIPTION",
    "ToolApprovalPolicies",
    "ToolApprovalPoliciesRequest",
    "validate_exact_non_empty_string",
    "validate_optional_id_list",
    "validate_selected_tools",
    "validate_tool_approval_policy_selection",
    "validate_tool_approval_policy_size",
]
