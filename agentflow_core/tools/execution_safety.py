"""Injection-resistant execution: what a tool does to the world, and when a person must confirm it.

Every tool declares its operation: ``read`` (the default), ``write`` (changes data in a provider or the host), or
``egress`` (sends data outside the workspace: posting, emailing, creating external issues). A write or egress tool
names the arguments that hold its targets (``targets=``), such as a channel, a recipient or a repository. A tool
whose ``requires=`` connection asks for a write or egress capability must declare at least that operation. A target
is a parameter name, or ``name[].field`` for a field of every object in a list parameter.

A conversation is marked as having read untrusted content as soon as any tool returns a result labelled
untrusted (``framework.tools.content_trust``) or comes from an external tool runtime (MCP servers, custom API
tools, sandboxed toolkits). The mark is written before the result reaches the model and persists for the
conversation, which its sub-agents and queued tools share.

After the mark, every write or egress call in an attended run:

* if it is egress, is refused (``TARGET_NOT_BOUND``) unless each target (the channel, recipient, repository or
  project the data goes to) was named by the user in the conversation, returned by a tool result that carries no
  content-trust label, returned in a declared directory field of a first-party directory lookup, or fixed by the
  workspace; untrusted content can never choose where data leaves to;
* waits for the user on an approval card whose ``execution_safety`` block names the operation, the exact targets
  and the tools that brought untrusted content in. Approval policies, agent overrides and automation
  pre-authorizations cannot waive it. Only an approved call runs, once.

Calls whose arguments the user gave or reviewed directly (a direct tool run, an artifact action) are not gated.
Unattended runs (automations, unattended goals) are not gated here; delegation grants with bound targets govern
them. Every confirmation outcome and refusal is written to ``admin_audit_events``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
import json
import re
from typing import TYPE_CHECKING, Any, Literal

import sqlalchemy as sa

from agentflow_core.content_provenance import content_trust_label
from agentflow_core.database.admin_audit_store import record_audit_event
from agentflow_core.database.connection import get_current_tenant, get_database
from agentflow_core.exceptions import ToolError
from agentflow_core.execution_contract import ToolOperation
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.provider_catalog.integrations import get_connection_provider
from agentflow_core.tools.registry import tool_registry
from agentflow_core.utils.db_session import session_scope, write_scope

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from agentflow_core.connections.requirements import Connection
    from agentflow_core.tools.runtime_context import ToolRuntimeContext

logger = get_logger()

TOOL_OPERATIONS: tuple[ToolOperation, ...] = ("read", "write", "egress")
_OPERATION_RANK: dict[str, int] = {"read": 0, "write": 1, "egress": 2}

EXECUTION_SAFETY_REASON_UNTRUSTED_CONTENT = "untrusted_content"
TARGET_NOT_BOUND_ERROR_TYPE = "TARGET_NOT_BOUND"
UNTRACKED_RUN_ERROR_TYPE = "EXECUTION_SAFETY_UNTRACKED_RUN"
UNDECLARED_WRITE_ERROR_TYPE = "UNDECLARED_WRITE_OPERATION"
EXECUTION_SAFETY_AUDIT_RESOURCE_TYPE = "tool_call"

ConfirmationOutcome = Literal["approved", "denied", "timed_out", "cancelled"]
_OUTCOME_ACTIONS: dict[str, str] = {
    "approved": "execution_safety.confirmed",
    "denied": "execution_safety.denied",
    "timed_out": "execution_safety.expired",
    "cancelled": "execution_safety.cancelled",
}
TARGET_REFUSED_ACTION = "execution_safety.target_refused"
TARGET_CHANGED_ACTION = "execution_safety.target_changed"
TARGETS_CHANGED_ERROR_TYPE = "APPROVAL_TARGETS_CHANGED"

# How many of a conversation's untrusted sources an approval card names; the newest come first.
MAX_CARD_SOURCES = 5

# Blocks the framework folds into a user turn (turn context, attached documents, mention context). What remains is
# the text the user typed.
_INJECTED_BLOCK_RE = re.compile(r"<([a-z][a-z0-9_]*)\b[^>]*>.*?</\1>", re.DOTALL)
_TARGET_SIGILS = "#@"
# A workspace directory lookup (``@tool(directory_fields=...)``) names the result fields that hold workspace-issued
# member ids, such as ``users[is_external=false].id``. Each segment is a key, optionally followed by ``[]`` (every item
# of a list) or ``[flag=true|false]`` (the list items whose boolean ``flag`` has that value).
_DIRECTORY_SEGMENT_RE = re.compile(
    r"^(?P<key>[A-Za-z_][A-Za-z0-9_]*)(?:\[(?:(?P<flag>[A-Za-z_][A-Za-z0-9_]*)=(?P<value>true|false))?\])?$"
)
_TARGET_RE = re.compile(r"^(?P<parameter>[A-Za-z_][A-Za-z0-9_]*)(?:\[\]\.(?P<field>[A-Za-z_][A-Za-z0-9_]*))?$")


def stricter_operation(left: ToolOperation, right: ToolOperation) -> ToolOperation:
    return left if _OPERATION_RANK[left] >= _OPERATION_RANK[right] else right


def validate_tool_operation(
    *,
    tool_name: str,
    operation: object,
    targets: object,
    parameter_names: Sequence[str],
    connection_requirements: Sequence[Connection],
) -> tuple[ToolOperation, tuple[str, ...]]:
    """Validate a tool's ``operation=`` and ``targets=`` against its parameters and its connection capabilities."""

    if operation not in TOOL_OPERATIONS:
        raise ValueError(f"Tool {tool_name!r} operation must be one of: read, write, egress")
    if isinstance(targets, str) or not isinstance(targets, tuple | list):
        raise TypeError(f"Tool {tool_name!r} targets must be a tuple of parameter names")
    declared_targets = tuple(targets)
    if operation == "read":
        if declared_targets:
            raise ValueError(f"Tool {tool_name!r} is a read tool and must not declare targets")
    else:
        if not declared_targets:
            raise ValueError(
                f"Tool {tool_name!r} is a {operation} tool and must name the parameters that hold its targets"
            )
        if len(set(declared_targets)) != len(declared_targets):
            raise ValueError(f"Tool {tool_name!r} names a target parameter twice")
        for name in declared_targets:
            match = _TARGET_RE.fullmatch(name) if isinstance(name, str) else None
            if match is None or match.group("parameter") not in parameter_names:
                raise ValueError(f"Tool {tool_name!r} target {name!r} is not one of its parameters")
    required: ToolOperation = "read"
    for requirement in connection_requirements:
        # Workspace requirements are API-key integrations, whose capabilities only read.
        if requirement.owner != "user" or requirement.provider is None:
            continue
        spec = get_connection_provider(requirement.provider).connection
        if spec is None:
            raise ValueError(f"Provider {requirement.provider!r} has no connection section")
        for capability_name in requirement.capabilities:
            required = stricter_operation(required, spec.capability(capability_name).operation)
    if _OPERATION_RANK[operation] < _OPERATION_RANK[required]:
        raise ValueError(
            f"Tool {tool_name!r} requires a {required} connection capability, so it must declare "
            f"operation={required!r}{' or egress' if required == 'write' else ''}"
        )
    return operation, declared_targets  # type: ignore[return-value]


@dataclass(frozen=True, slots=True)
class UntrustedSource:
    """A tool that brought untrusted content into the conversation, and the label its result carried."""

    tool_name: str
    content_trust: str

    def to_dict(self) -> dict[str, str]:
        return {"tool_name": self.tool_name, "content_trust": self.content_trust}


@dataclass(frozen=True, slots=True)
class SafetyTarget:
    """One target value of a write or egress call and the argument that holds it."""

    argument: str
    value: str

    def to_dict(self) -> dict[str, str]:
        return {"argument": self.argument, "value": self.value}


@dataclass(frozen=True, slots=True)
class ExecutionSafetyConfirmation:
    """What a write or egress call after untrusted content shows on its approval card (``execution_safety``)."""

    operation: ToolOperation
    targets: tuple[SafetyTarget, ...]
    untrusted_sources: tuple[UntrustedSource, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "reason": EXECUTION_SAFETY_REASON_UNTRUSTED_CONTENT,
            "operation": self.operation,
            "targets": [target.to_dict() for target in self.targets],
            "untrusted_sources": [source.to_dict() for source in self.untrusted_sources],
        }


async def record_untrusted_content(*, conversation_id: str, tool_name: str, content_trust: str, call_id: str) -> None:
    """Mark ``conversation_id`` as having read untrusted content from ``tool_name``. One statement; idempotent.

    Boundary: the mark commits before the result reaches the model, so no caller transaction can roll it back.
    """
    db = await get_database()
    async with write_scope(db, None) as session:
        await session.execute(
            sa.text(
                """
                INSERT INTO conversation_untrusted_content (conversation_id, tool_name, content_trust, first_call_id)
                VALUES (:conversation_id, :tool_name, :content_trust, :call_id)
                ON CONFLICT (conversation_id, tool_name, content_trust)
                DO UPDATE SET last_seen_at = now()
                """
            ),
            {
                "conversation_id": conversation_id,
                "tool_name": tool_name,
                "content_trust": content_trust,
                "call_id": call_id,
            },
        )


async def conversation_untrusted_sources(
    conversation_id: str, *, session: AsyncSession | None = None
) -> tuple[UntrustedSource, ...]:
    """The newest tools that brought untrusted content into the conversation; empty when it has read none."""
    db = await get_database()
    async with session_scope(db, session) as scoped:
        rows = (
            await scoped.execute(
                sa.text(
                    """
                    SELECT tool_name, content_trust
                    FROM conversation_untrusted_content
                    WHERE conversation_id = :conversation_id
                    ORDER BY last_seen_at DESC, tool_name, content_trust
                    LIMIT :limit
                    """
                ),
                {"conversation_id": conversation_id, "limit": MAX_CARD_SOURCES},
            )
        ).all()
    return tuple(UntrustedSource(tool_name=row.tool_name, content_trust=row.content_trust) for row in rows)


def _target_parameter(target: str) -> str:
    match = _TARGET_RE.fullmatch(target)
    if match is None:
        raise ValueError(f"{target!r} is not a target declaration")
    return match.group("parameter")


def call_targets(tool_name: str, targets: Sequence[str], arguments: Mapping[str, Any]) -> tuple[SafetyTarget, ...]:
    """The target values of one call: each declared target argument's text, each text in its list, or the named
    field of each object in its list (``name[].field``)."""
    values: list[SafetyTarget] = []
    for argument in targets:
        match = _TARGET_RE.fullmatch(argument)
        if match is None:
            raise ValueError(f"{tool_name} target {argument!r} is not a target declaration")
        value = arguments.get(_target_parameter(argument))
        if value is None:
            continue
        items = value if isinstance(value, list | tuple) else [value]
        field = match.group("field")
        if field is not None:
            items = [item.get(field) if isinstance(item, Mapping) else item for item in items]
        for item in items:
            if not isinstance(item, str):
                raise ToolError(
                    f"{tool_name} target {argument!r} must be text or a list of text.",
                    tool_name=tool_name,
                    details={"argument": argument},
                    is_retryable=False,
                    error_type="VALIDATION_ERROR",
                )
            values.append(SafetyTarget(argument=argument, value=item))
    return tuple(values)


def _message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            item["text"] for item in content if isinstance(item, dict) and isinstance(item.get("text"), str)
        )
    return ""


def _called_tool_names(history: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    """Tool-call id to tool name, from the assistant turns that made the calls."""
    names: dict[str, str] = {}
    for message in history:
        if message.get("role") != "assistant":
            continue
        for call in message.get("tool_calls") or ():
            function = call.get("function") if isinstance(call, Mapping) else None
            if (
                isinstance(function, Mapping)
                and isinstance(call.get("id"), str)
                and isinstance(function.get("name"), str)
            ):
                names[call["id"]] = function["name"]
    return names


def validate_directory_fields(*, tool_name: str, operation: ToolOperation, directory_fields: object) -> tuple[str, ...]:
    """Validate ``directory_fields=``: result paths of a read tool that hold workspace-issued member ids."""
    if isinstance(directory_fields, str) or not isinstance(directory_fields, tuple | list):
        raise TypeError(f"Tool {tool_name!r} directory_fields must be a tuple of result paths")
    fields = tuple(directory_fields)
    if fields and operation != "read":
        raise ValueError(f"Tool {tool_name!r} declares directory_fields, so it must be a read tool")
    for path in fields:
        if not isinstance(path, str) or not all(_DIRECTORY_SEGMENT_RE.fullmatch(part) for part in path.split(".")):
            raise ValueError(f"Tool {tool_name!r} directory field {path!r} is not a result path")
    if len(set(fields)) != len(fields):
        raise ValueError(f"Tool {tool_name!r} names a directory field twice")
    return fields


def directory_values(result: Any, path: str) -> list[str]:
    """The text values at one ``directory_fields`` path of a result."""
    nodes: list[Any] = [result]
    for part in path.split("."):
        match = _DIRECTORY_SEGMENT_RE.fullmatch(part)
        if match is None:
            raise ValueError(f"{path!r} is not a directory field path")
        key = match.group("key")
        selects_items = part.endswith("]")
        flag, wanted = match.group("flag"), match.group("value") == "true"
        next_nodes: list[Any] = []
        for node in nodes:
            value = node.get(key) if isinstance(node, Mapping) else None
            if not selects_items:
                next_nodes.append(value)
            elif isinstance(value, list):
                next_nodes.extend(
                    item for item in value if flag is None or (isinstance(item, Mapping) and item.get(flag) is wanted)
                )
        nodes = next_nodes
    return [node for node in nodes if isinstance(node, str) and node]


def _first_party_tool(tool_name: str | None) -> Any:
    """The registered first-party tool that produced a result, or ``None`` for an external runtime (MCP, custom API,
    toolkit) or an untraceable call."""

    if tool_name is None:
        return None
    tool = tool_registry.get_tool(tool_name)
    return tool if tool is not None and not tool.returns_external_content else None


def _parsed_result(content: Any) -> Any:
    if not isinstance(content, str):
        return content
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        return None


def bound_target_text(history: Iterable[Mapping[str, Any]]) -> str:
    """The text a target may be bound by: what the user typed, results of first-party tools that carry no
    content-trust label, and the declared directory fields of first-party directory lookups (whose other, free-text
    fields stay untrusted). A result whose call cannot be traced to a first-party tool binds nothing."""
    messages = list(history)
    called = _called_tool_names(messages)
    parts: list[str] = []
    for message in messages:
        role = message.get("role")
        if role == "user":
            parts.append(_INJECTED_BLOCK_RE.sub(" ", _message_text(message.get("content"))))
        elif role == "tool":
            call_id = message.get("tool_call_id")
            tool = _first_party_tool(called.get(call_id) if isinstance(call_id, str) else None)
            if tool is None:
                continue
            content = message.get("content")
            text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False, default=str)
            if content_trust_label(text) is None:
                parts.append(text)
            elif tool.directory_fields:
                result = _parsed_result(content)
                for path in tool.directory_fields:
                    parts.extend(directory_values(result, path))
    return "\n".join(parts).casefold()


def target_is_bound(value: str, bound_text: str) -> bool:
    """Whether ``value`` (without a leading ``#`` or ``@``) appears as a whole token in ``bound_text``.

    A token is not part of a longer name: ``example.com`` is not bound by ``evil-example.com``,
    ``evil.example.com``, ``bob@example.com`` or ``example.com.evil``. A sentence's closing period may follow it.
    """
    needle = value.strip().lstrip(_TARGET_SIGILS).strip().casefold()
    if not needle:
        return False
    return re.search(rf"(?<![\w.@-]){re.escape(needle)}(?![\w@-]|\.[\w])", bound_text) is not None


def _is_attended(runtime: ToolRuntimeContext) -> bool:
    return not runtime.client.automated and not runtime.client.goal_unattended


async def require_execution_safety(
    *,
    tool_name: str,
    operation: ToolOperation,
    targets: Sequence[str],
    arguments: Mapping[str, Any],
    fixed_arguments: frozenset[str],
    runtime: ToolRuntimeContext,
) -> ExecutionSafetyConfirmation | None:
    """The confirmation this call needs, ``None`` when it may run as is; raises when it may not run at all.

    ``fixed_arguments`` are the workspace's locked arguments: a target the workspace fixed is bound.
    """
    if operation == "read" or runtime.execution.arguments_from_user or not _is_attended(runtime):
        return None
    conversation_id = runtime.conversation.conversation_id
    if conversation_id is None:
        raise ToolError(
            f"{tool_name} changes or sends data, which needs a conversation to check what the agent has read. "
            "Run it from a chat.",
            tool_name=tool_name,
            is_retryable=False,
            error_type=UNTRACKED_RUN_ERROR_TYPE,
        )
    sources = await conversation_untrusted_sources(conversation_id)
    if not sources:
        return None
    call_target_values = call_targets(tool_name, targets, arguments)
    bound_text = bound_target_text(runtime.conversation.history)
    unbound = tuple(
        target
        for target in call_target_values
        if operation == "egress"
        and _target_parameter(target.argument) not in fixed_arguments
        and not target_is_bound(target.value, bound_text)
    )
    if unbound:
        await _audit(
            runtime,
            action=TARGET_REFUSED_ACTION,
            tool_name=tool_name,
            after={
                "tool_name": tool_name,
                "operation": operation,
                "conversation_id": conversation_id,
                "unbound_targets": [target.to_dict() for target in unbound],
                "untrusted_sources": [source.to_dict() for source in sources],
            },
        )
        raise ToolError(
            f"{tool_name} was not run: this conversation contains content from outside the workspace, and "
            f"{', '.join(repr(target.value) for target in unbound)} was not named by the user or returned by a "
            "trusted lookup. Ask the user to confirm the exact target in chat, then call the tool again.",
            tool_name=tool_name,
            details={"unbound_targets": [target.to_dict() for target in unbound]},
            is_retryable=False,
            error_type=TARGET_NOT_BOUND_ERROR_TYPE,
        )
    return ExecutionSafetyConfirmation(operation=operation, targets=call_target_values, untrusted_sources=sources)


async def record_confirmation_outcome(
    *,
    confirmation: ExecutionSafetyConfirmation,
    outcome: ConfirmationOutcome,
    tool_name: str,
    approval_request_id: str | None,
    arguments: Mapping[str, Any],
    targets: Sequence[str],
    runtime: ToolRuntimeContext,
) -> None:
    """Audit how the user answered a safety confirmation.

    An approval whose edited arguments name different targets than the card showed is refused
    (``APPROVAL_TARGETS_CHANGED``): only the targets the user confirmed may run.
    """
    approved_targets = call_targets(tool_name, targets, arguments) if outcome == "approved" else confirmation.targets
    if approved_targets != confirmation.targets:
        await _audit(
            runtime,
            action=TARGET_CHANGED_ACTION,
            tool_name=tool_name,
            after={
                "tool_name": tool_name,
                "operation": confirmation.operation,
                "conversation_id": runtime.conversation.conversation_id,
                "approval_request_id": approval_request_id,
                "confirmed_targets": [target.to_dict() for target in confirmation.targets],
                "edited_targets": [target.to_dict() for target in approved_targets],
            },
        )
        raise ToolError(
            f"{tool_name} was not run: the approval changed its target. Call the tool again with the new target so "
            "the user can confirm it.",
            tool_name=tool_name,
            details={"edited_targets": [target.to_dict() for target in approved_targets]},
            is_retryable=False,
            error_type=TARGETS_CHANGED_ERROR_TYPE,
        )
    await _audit(
        runtime,
        action=_OUTCOME_ACTIONS[outcome],
        tool_name=tool_name,
        after={
            "tool_name": tool_name,
            "operation": confirmation.operation,
            "conversation_id": runtime.conversation.conversation_id,
            "approval_request_id": approval_request_id,
            "targets": [target.to_dict() for target in approved_targets],
            "untrusted_sources": [source.to_dict() for source in confirmation.untrusted_sources],
        },
    )


async def _audit(runtime: ToolRuntimeContext, *, action: str, tool_name: str, after: dict[str, Any]) -> None:
    tenant = get_current_tenant()
    actor = runtime.identity.user_id
    if not tenant or not actor:
        raise ToolError(
            f"{tool_name} needs an authenticated tenant and user to record its safety check.",
            tool_name=tool_name,
            is_retryable=False,
            error_type=UNTRACKED_RUN_ERROR_TYPE,
        )
    await record_audit_event(
        tenant_name=tenant,
        actor_user_id=actor,
        actor_principal_kind="human",
        action=action,
        resource_type=EXECUTION_SAFETY_AUDIT_RESOURCE_TYPE,
        resource_id=runtime.execution.call_id,
        before=None,
        after=after,
    )
    logger.info(
        f"Execution safety: {action} for {tool_name}",
        event=action,
        data={"tool_name": tool_name, "call_id": runtime.execution.call_id},
    )


def require_write_operation(runtime: ToolRuntimeContext, *, tool_name: str) -> None:
    """Refuse a write unless the calling tool declared ``operation="write"`` or ``"egress"``.

    Host write helpers call this before they act, so a tool cannot change or send data without passing through
    the execution-safety gate its declaration enables.
    """
    if runtime.execution.operation == "read":
        raise ToolError(
            f"{tool_name} performs a write but is declared as a read tool; declare operation='write' or 'egress'.",
            tool_name=tool_name,
            is_retryable=False,
            error_type=UNDECLARED_WRITE_ERROR_TYPE,
        )


__all__ = [
    "EXECUTION_SAFETY_AUDIT_RESOURCE_TYPE",
    "EXECUTION_SAFETY_REASON_UNTRUSTED_CONTENT",
    "MAX_CARD_SOURCES",
    "TARGET_NOT_BOUND_ERROR_TYPE",
    "TARGET_REFUSED_ACTION",
    "TOOL_OPERATIONS",
    "UNDECLARED_WRITE_ERROR_TYPE",
    "UNTRACKED_RUN_ERROR_TYPE",
    "ExecutionSafetyConfirmation",
    "SafetyTarget",
    "ToolOperation",
    "UntrustedSource",
    "bound_target_text",
    "call_targets",
    "conversation_untrusted_sources",
    "record_confirmation_outcome",
    "record_untrusted_content",
    "require_execution_safety",
    "require_write_operation",
    "stricter_operation",
    "target_is_bound",
    "directory_values",
    "validate_directory_fields",
    "validate_tool_operation",
]
