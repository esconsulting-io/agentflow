"""Validate selected tools, choices and approval policies before a turn."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints.chat_preparation import PreparedActiveGoal, prepare_active_goal
from agentflow_core.app.endpoints.shared import BaseAgentRequest
from agentflow_core.approval_config import ApprovalConfig
from agentflow_core.approvals.tool_pre_authorization import effective_pre_authorized_tools
from agentflow_core.context.tool_context import set_tool_approval_policies, set_tools
from agentflow_core.database.base import ConversationData
from agentflow_core.error_codes import ErrorCode
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.tools.registry import tool_registry


class _ToolCatalogResolver(Protocol):
    async def bind_runtime_artifact_types(self, request_context: RuntimeContext) -> frozenset[str]: ...

    def resolve_selected_tool_names(
        self,
        selected_tools: list[str] | None,
        *,
        request_context: RuntimeContext | None = None,
    ) -> set[str]: ...


def _resolve_selected_tools_for_request(
    tool_catalog: _ToolCatalogResolver,
    request: BaseAgentRequest,
    *,
    request_context: RuntimeContext | None = None,
) -> set[str]:
    """Resolve ``request.selected_tools`` to enabled tool names, raising 400 on unknowns.

    ``None`` resolves to the full assigned catalog, an empty list resolves to
    no tools, and a non-empty list resolves to the requested assigned subset.
    Tool selections also include their assigned catalog companions. ``tool_choice`` and
    ``tool_approval_policies`` validate against that same resolved set.
    """
    try:
        return tool_catalog.resolve_selected_tool_names(request.selected_tools, request_context=request_context)
    except ValueError as exc:
        raise ApiError(400, ErrorCode.TOOL_SELECTION_INVALID, str(exc)) from exc


def _request_needs_tool_validation(request: BaseAgentRequest) -> bool:
    """Whether any tool-selection field requires catalog-aware validation.

    Every request still resolves and binds its exact callable tool names before
    prompt blocks render; this only skips the additional choice/policy checks.
    """
    return bool(
        request.selected_tools is not None
        or (request.tool_choice is not None and request.tool_choice != "auto")
        or request.tool_approval_policies is not None
    )


def _resolve_and_validate_tools(
    tool_catalog: _ToolCatalogResolver,
    request: BaseAgentRequest,
    current_user: AuthenticatedPrincipal,
    *,
    request_context: RuntimeContext,
) -> str | dict[str, list[str]] | None:
    """Resolve and bind the turn's tool catalog, then run every tool-gate check.

    Validates ``selected_tools``, ``tool_choice``, and binds
    ``tool_approval_policies`` against a single catalog resolution, returning
    the resolved approval-policy context (or ``None``). The exact callable set
    is always bound before prompt blocks render.
    Prompt snapshots are built before ``Agent._prepare_run``, so the resolved
    catalog is bound even when the request does not configure a tool filter.
    Validation and approval-policy work still short-circuit when none of those
    fields are present.
    """
    selected_tool_names = _resolve_selected_tools_for_request(
        tool_catalog,
        request,
        request_context=request_context,
    )
    set_tools(selected_tool_names)
    if not _request_needs_tool_validation(request):
        return None
    _validate_tool_choice_for_request(
        tool_catalog,
        request,
        selected_tool_names,
        request_context=request_context,
    )
    return _bind_tool_approval_policies(
        tool_catalog,
        request,
        current_user,
        selected_tool_names,
        request_context=request_context,
    )


def _tool_choice_function_name(tool_choice: str | dict[str, Any] | None) -> str | None:
    if not isinstance(tool_choice, dict):
        return None
    function = tool_choice.get("function")
    if not isinstance(function, dict):
        return None
    name = function.get("name")
    return name if isinstance(name, str) else None


def _validate_tool_choice_for_request(
    tool_catalog: _ToolCatalogResolver,
    request: BaseAgentRequest,
    available_tool_names: set[str],
    *,
    request_context: RuntimeContext | None = None,
) -> None:
    if request.tool_choice is None or request.tool_choice == "auto":
        return
    if not available_tool_names:
        raise ApiError(422, ErrorCode.TOOL_CHOICE_EMPTY, "tool_choice requires at least one enabled tool")
    if request.tool_choice == "required":
        return

    function_name = _tool_choice_function_name(request.tool_choice)
    if function_name is None:
        raise ApiError(422, ErrorCode.TOOL_CHOICE_INVALID, "tool_choice function choice is malformed")
    try:
        resolved_tool_names = tool_catalog.resolve_selected_tool_names(
            [function_name],
            request_context=request_context,
        )
    except ValueError:
        resolved_tool_names = set()
    if not resolved_tool_names:
        raise ApiError(422, ErrorCode.TOOL_CHOICE_UNKNOWN, f"tool_choice references unknown tool: {function_name}")
    if not resolved_tool_names <= available_tool_names:
        raise ApiError(
            422,
            ErrorCode.TOOL_CHOICE_EXCLUDED,
            f"tool_choice references a tool excluded by selected_tools: {function_name}",
        )


def _resolve_policy_tool_names(
    tool_catalog: _ToolCatalogResolver,
    tool_names: list[str],
    *,
    field_name: str,
    request_context: RuntimeContext | None = None,
) -> set[str]:
    resolved: set[str] = set()
    unresolved: list[str] = []
    for tool_name in tool_names:
        try:
            names = tool_catalog.resolve_selected_tool_names([tool_name], request_context=request_context)
        except ValueError:
            names = set()
        if not names:
            unresolved.append(tool_name)
        resolved.update(names)
    if unresolved:
        raise ApiError(
            400, ErrorCode.TOOL_REFERENCE_UNKNOWN, f"{field_name} contains unknown tools: {sorted(unresolved)}"
        )
    return resolved


def _bind_tool_approval_policies(
    tool_catalog: _ToolCatalogResolver,
    request: BaseAgentRequest,
    current_user: AuthenticatedPrincipal,
    selected_tool_names: set[str],
    *,
    request_context: RuntimeContext | None = None,
) -> str | dict[str, list[str]] | None:
    policy = request.tool_approval_policies
    if policy is None:
        return None
    # Trusted workflow execution is a service credential: a plain machine principal, or one that signs a run on
    # behalf of the workflow's owner (the API's run-as-owner token). A person's own token cannot set policies.
    if not current_user.is_machine and current_user.delegated_actor is None:
        raise ApiError(
            403,
            ErrorCode.APPROVAL_POLICY_FORBIDDEN,
            "tool_approval_policies can only be set by trusted workflow execution.",
        )
    if isinstance(policy, str):
        set_tool_approval_policies(policy)
        return policy

    always_require_approval = _resolve_policy_tool_names(
        tool_catalog,
        policy.always.tool_names if policy.always else [],
        field_name="tool_approval_policies.always.tool_names",
        request_context=request_context,
    )
    never_require_approval = _resolve_policy_tool_names(
        tool_catalog,
        policy.never.tool_names if policy.never else [],
        field_name="tool_approval_policies.never.tool_names",
        request_context=request_context,
    )
    conflict = always_require_approval & never_require_approval
    if conflict:
        raise ApiError(
            400,
            ErrorCode.APPROVAL_POLICY_CONFLICT,
            f"tool_approval_policies contains conflicting tools: {sorted(conflict)}",
        )
    unavailable_tools = (always_require_approval | never_require_approval) - selected_tool_names
    if unavailable_tools:
        raise ApiError(
            400,
            ErrorCode.APPROVAL_TOOL_DISABLED,
            f"tool_approval_policies can only reference enabled tools: {sorted(unavailable_tools)}",
        )

    resolved_policy: dict[str, list[str]] = {}
    if always_require_approval:
        resolved_policy["always"] = sorted(always_require_approval)
    if never_require_approval:
        resolved_policy["never"] = sorted(never_require_approval)
    set_tool_approval_policies(resolved_policy)
    return resolved_policy


def _bind_tool_pre_authorizations(request: BaseAgentRequest, current_user: AuthenticatedPrincipal) -> list[str] | None:
    """Resolve the automation owner's tool grants that hold for this run (see tool_pre_authorization)."""
    grants = request.tool_pre_authorizations
    if grants is None:
        return None
    if not current_user.is_machine and current_user.delegated_actor is None:
        raise ApiError(
            403,
            ErrorCode.PREAUTHORIZATION_FORBIDDEN,
            "tool_pre_authorizations can only be set by trusted workflow execution.",
        )
    declared: dict[str, ApprovalConfig | None] = {}
    for grant in grants:
        tool = tool_registry.get_tool(grant.tool_name)
        declared[grant.tool_name] = None if tool is None else tool.approval_config
    return effective_pre_authorized_tools(grants, principal=current_user, declared_approvals=declared)


@dataclass(slots=True)
class _ToolPreflightState:
    # Whether memory is on for the turn; the preflight catalog omits the memory tools when it is off.
    memory_enabled: bool
    chat_search_enabled: bool = False
    approval_policy_context: str | dict[str, list[str]] | None = None
    prepared_active_goal: PreparedActiveGoal | None = None


async def _prepare_tool_preflight(
    conversation: ConversationData | None,
    *,
    state: _ToolPreflightState,
    tool_catalog: _ToolCatalogResolver,
    request: BaseAgentRequest,
    current_user: AuthenticatedPrincipal,
    surface: str,
) -> None:
    """Resolve tool controls against the runtime visibility for this turn."""
    if conversation is None:
        state.prepared_active_goal = PreparedActiveGoal(snapshot=None, duration_ms=None)
    else:
        state.prepared_active_goal = await prepare_active_goal(
            conversation,
            conversation_id=conversation.id,
            surface=surface,
        )
    request_context = RuntimeContext(
        goal_mode_active=state.prepared_active_goal.snapshot is not None,
        artifacts=request.artifacts,
        memory_enabled=state.memory_enabled,
        chat_search_enabled=state.chat_search_enabled,
    )
    await tool_catalog.bind_runtime_artifact_types(request_context)
    state.approval_policy_context = _resolve_and_validate_tools(
        tool_catalog,
        request,
        current_user,
        request_context=request_context,
    )


def _tool_preflight_before_conversation_create(
    *,
    state: _ToolPreflightState,
    tool_catalog: _ToolCatalogResolver,
    request: BaseAgentRequest,
    current_user: AuthenticatedPrincipal,
    surface: str,
) -> Callable[[], Awaitable[None]] | None:
    if not _request_needs_tool_validation(request):
        return None

    async def prepare() -> None:
        await _prepare_tool_preflight(
            None,
            state=state,
            tool_catalog=tool_catalog,
            request=request,
            current_user=current_user,
            surface=surface,
        )

    return prepare
