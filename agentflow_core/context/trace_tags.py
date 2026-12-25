"""Build model span tags from the active execution and request."""

from __future__ import annotations

from typing import Any, Protocol

from agentflow_core.context.tool_context import get_tenant_id, get_user_id


class _ExecutionTags(Protocol):
    call_id: str
    root_call_id: str | None
    parent_call_id: str | None
    conversation_id: str | None
    message_id: str | None
    tenant_id: str | None
    user_id: str | None
    depth: int


class _RequestTags(Protocol):
    user_name: str | None
    user_email: str | None
    user_company: str | None
    user_title: str | None
    user_department: str | None
    user_timezone: str | None


def _stringify_llmobs_tag(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return str(value)


def build_llmobs_context_tags(
    context: _ExecutionTags,
    *,
    executable_name: str | None = None,
    executable_role: str | None = None,
    request_context: _RequestTags | None = None,
) -> dict[str, str]:
    """Build flat tags for Datadog LLM Observability and APM spans.

    Pulls call_id / root_call_id / parent_call_id / conversation_id /
    message_id / session_id / tenant_id / user_id / depth from the
    ``ExecutionContext`` and splats user fields from ``RuntimeContext``
    if provided. Empty / None values are dropped.
    """
    tags: dict[str, str] = {}

    def _set(key: str, value: Any | None) -> None:
        if value is None:
            return
        text = _stringify_llmobs_tag(value).strip()
        if text:
            tags[key] = text

    _set("call_id", context.call_id)
    _set("root_call_id", context.root_call_id)
    _set("parent_call_id", context.parent_call_id)
    _set("conversation_id", context.conversation_id)
    _set("message_id", context.message_id)
    _set("session_id", context.conversation_id or context.root_call_id or context.call_id)
    _set("tenant_id", context.tenant_id or get_tenant_id())
    _set("user_id", context.user_id or get_user_id())
    _set("execution.depth", context.depth)
    if executable_name:
        _set("executable.name", executable_name)
    if executable_role:
        _set("executable.role", executable_role)

    if request_context is not None:
        _set("user_name", request_context.user_name)
        _set("user_email", request_context.user_email)
        _set("user_company", request_context.user_company)
        _set("user_title", request_context.user_title)
        _set("user_department", request_context.user_department)
        _set("user_timezone", request_context.user_timezone)

    return tags
