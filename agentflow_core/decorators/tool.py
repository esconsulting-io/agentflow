"""The ``@tool`` decorator: turn a function into a registered ``Tool``.

The function's signature becomes the tool's parameter schema, and its Google-style docstring supplies the tool
description and the per-parameter descriptions::

    @tool(auth="internal")
    def add_numbers(x: int, y: int) -> int:
        '''Add two numbers together.

        Args:
            x: First number to add.
            y: Second number to add.
        '''
        return x + y

    add_numbers(5, 3)  # 8: the decorated function stays callable
    add_numbers.get()  # the registered Tool
"""

from collections.abc import Callable, Sequence
import functools
import inspect
import re
from typing import Any, Generic, Literal, ParamSpec, TypeVar

import docstring_parser

from agentflow_core.approval_config import ApprovalConfig
from agentflow_core.artifacts.defaults import ProgressPhraseInput
from agentflow_core.base_client import get_client_dependencies
from agentflow_core.connections.requirements import Connection
from agentflow_core.decorators.exceptions import InvalidDefinitionError
from agentflow_core.exceptions import MalformedSchemaError
from agentflow_core.integrations.dependency_metadata import (
    ToolIntegrationDependencyInput,
    normalize_tool_integration_dependencies,
)
from agentflow_core.tool_auth import ToolAuth
from agentflow_core.tools.execution_safety import ToolOperation
from agentflow_core.tools.registry import tool_registry
from agentflow_core.tools.tool import (
    TOOL_RUNTIME_VISIBILITY_ALWAYS,
    PreApprovalCheck,
    Tool,
    ToolConcurrencyMode,
    ToolResultCacheMode,
    ToolRuntimeVisibility,
    ToolSideEffects,
)

P = ParamSpec("P")
R = TypeVar("R")
ApprovalConfigInput = bool | ApprovalConfig | dict[str, Any]

_DOCSTRING_ARGS_SECTION = re.compile(r"^Args:\s*$", re.MULTILINE)


def parse_tool_docstring(docstring: str) -> tuple[str, dict[str, str]]:
    """Return a tool docstring's narrative description and its Google-style ``Args:`` parameter descriptions.

    The description is the summary plus long description, without the Args/Returns/Raises sections. The parameter
    descriptions become the provider-facing descriptions in the tool schema.

    Raises:
        ValueError: The docstring has an ``Args:`` section but no parameter parses from it. ``docstring_parser``
            reads a docstring that opens with ``Args:`` (no summary line) as reST with no parameters.
        docstring_parser.ParseError: The docstring is malformed.
    """
    if not docstring:
        return "", {}
    parsed = docstring_parser.parse(docstring)
    if not parsed.params and _DOCSTRING_ARGS_SECTION.search(docstring):
        raise ValueError(
            "docstring has an Args section that parses to no parameters; start the docstring with a summary line "
            "before Args."
        )
    param_descriptions = {
        param.arg_name: param.description.strip() for param in parsed.params if param.arg_name and param.description
    }
    return (parsed.description or "").strip(), param_descriptions


class DecoratedToolFunction(Generic[P, R]):
    """The value ``@tool`` returns: calling it runs the original function, and ``get()`` returns its ``Tool``.

    ``func`` is the original function and ``tool_instance`` the registered ``Tool``.
    """

    def __init__(self, func: Callable[P, R], tool_instance: Tool):
        functools.update_wrapper(self, func)
        self.func = func
        self.tool_instance = tool_instance

    def __call__(self, *args: P.args, **kwargs: P.kwargs) -> R:
        return self.func(*args, **kwargs)

    def get(self) -> Tool:
        """Return the registered ``Tool``."""
        return self.tool_instance


def tool(
    *,
    name: str | None = None,
    label: str | None = None,
    description: str | None = None,
    tags: list[str] | None = None,
    group: str | None = None,
    icon: str | None = None,
    icon_color: str | None = None,
    icon_variant: str | None = None,
    timeout: float | None = None,
    auth: ToolAuth | None = None,
    supports_async: bool = False,
    async_execution: Literal["worker", "native"] = "worker",
    concurrency: ToolConcurrencyMode = "bounded",
    parallel_safe: bool = False,
    side_effects: ToolSideEffects = "unclassified",
    conversation_local: bool = False,
    runtime_visibility: ToolRuntimeVisibility = TOOL_RUNTIME_VISIBILITY_ALWAYS,
    requires_sub_agents: bool = False,
    required_artifacts: tuple[str, ...] = (),
    required_skills: tuple[str, ...] = (),
    requires_background_run: bool = False,
    require_approval: ApprovalConfigInput = False,
    pre_approval_check: PreApprovalCheck | None = None,
    approval_condition: str | None = None,
    automated_runs: bool = True,
    integration_dependencies: tuple[ToolIntegrationDependencyInput, ...] | list[ToolIntegrationDependencyInput] = (),
    requires: tuple[Connection, ...] | list[Connection] = (),
    operation: ToolOperation = "read",
    targets: tuple[str, ...] = (),
    directory_fields: tuple[str, ...] = (),
    timeline_source: str | None = None,
    show_prompt_to_user: bool = False,
    show_in_timeline: bool = True,
    show_in_panel: bool = False,
    evictable: bool = False,
    cache: ToolResultCacheMode = "never",
    progress_updates: Sequence[ProgressPhraseInput] = (),
    argument_validator: Callable[[dict[str, Any]], object] | None = None,
) -> Callable[[Callable[P, R]], DecoratedToolFunction[P, R]]:
    """Build a ``Tool`` from the decorated function and register it in the global tool registry.

    The tool's parameter schema comes from the function signature. Its description and parameter descriptions come
    from the function's Google-style docstring unless ``description`` is given.

    Args:
        name: Tool name. Defaults to the function name.
        label: Display label. Defaults to a label derived from the tool name.
        description: Model-facing description. Defaults to the docstring's summary and long description.
        tags: Distinct, non-blank tags without surrounding whitespace.
        group: Catalog group the tool is listed under.
        icon: Icon key for UI display.
        icon_color: Icon color, for example "blue".
        icon_variant: Icon variant (outline, solid).
        timeout: Execution timeout in seconds. Defaults to ``DEFAULT_EXECUTABLE_TIMEOUT``.
        auth: Execution auth contract: "user", "service" or "internal".
        supports_async: Whether the tool exposes the framework-owned blocking control for background execution.
            Requires ``auth="service"`` or ``auth="internal"``.
        async_execution: ``worker`` dispatches background calls through the batch worker. ``native`` uses the
            callable's own durable asynchronous transport; blocking defaults to false and is passed in runtime.
        runtime_visibility: Whether the tool is always visible, goal-mode only, or direct-run only.
        concurrency: Bounded operations share root and tenant capacity. Coordination is reserved for tools
            waiting on or controlling user/parent/child/event work; they must not occupy their children's capacity.
        parallel_safe: The implementation may overlap other explicitly safe operations in the same root.
        conversation_local: All effects are confined to the current conversation, including in isolated runs.
        side_effects: Replay policy; idempotent implementations own external-operation deduplication.
            Undeclared operations run exclusively. This is code-owned, not a model or tenant override.
        requires_sub_agents: Whether the tool only acts on sub-agents the calling agent delegates to, so an agent
            with no sub-agents is never offered it.
        required_artifacts: Artifact types the tool produces. The tool is offered and callable only in runs where
            every one is assigned to the agent and runtime-enabled, and tenant convergence grants them alongside
            the tool's system-default assignment.
        required_skills: Skills that teach the tool's workflow. A run that offers the tool includes them (and
            ``load_skill``) through the resource dependency graph, without persisting skill assignments.
        requires_background_run: Whether the tool only works inside a background (non-blocking) delegated run, so
            it is offered only there. An agent that inherits its parent's tools still holds its own assignment of
            such a tool, checked against its own agent id.
        require_approval: Whether a call needs user approval before it runs: a bool, an ``ApprovalConfig``, or
            the ``ApprovalConfig`` fields as a dict.
        pre_approval_check: Async check run with the call's typed arguments and runtime before any approval is
            requested. Raise a typed ``ToolError`` from it to fail a call that would fail anyway, with no approval
            card. Arguments shown for a prechecked tool are fixed for that approval. To change them,
            request a new preview.
        approval_condition: When a call needs approval although the tool declares none (its
            ``pre_approval_check`` returns ``RequiredApproval``), in plain words. Published in the agent manifest.
        automated_runs: False keeps the tool out of automated (unattended workflow) runs.
        integration_dependencies: First-party provider integrations the tool can use.
        requires: ``Connection`` entries naming the provider accounts the tool calls, whose account it acts with,
            and the capabilities it needs. The tool must be async and take a ``ToolRuntimeContext``; before it runs
            the invoking member's default accounts are bound to ``runtime.connections``, and a missing one fails
            the call with a ``ConnectionRequiredError`` naming what to connect.
        operation: What the tool does to the world: "read", "write" (changes data in a provider or the host) or
            "egress" (sends data outside the workspace). At least the strongest operation of its ``requires=``
            capabilities. After the conversation has read untrusted content, a write or egress call in an attended
            run waits for the user's confirmation (see ``framework.tools.execution_safety``).
        targets: For a write or egress tool, the parameters that hold what it writes to or sends to (a channel, a
            recipient, a repository); the confirmation names their values. A read tool declares none.
        directory_fields: For a first-party lookup of the workspace's own members, the result paths that hold their
            workspace-issued ids (``users[is_external=false].id``). Those values can bind an egress target even when
            the result carries an untrusted label for its free-text fields; the rest of the result binds nothing.
        timeline_source: Kind of sources the tool produces for the conversation timeline, for example "emails".
        show_prompt_to_user: Whether user-interaction prompt events from the tool are promoted to the user in the
            timeline.
        show_in_timeline: Whether the tool's container appears in the timeline.
        show_in_panel: Whether the tool's result opens a sidebar panel.
        evictable: Whether conversation hydration may replace a large, stale result of this tool with an
            eviction marker.
        cache: Whether result caching is disabled ("never"), size-thresholded ("threshold"), or unconditional
            ("always").
        progress_updates: ``ProgressPhrase`` entries (or ``(phase, status)`` pairs) shown in rotation while the
            tool runs.
        argument_validator: Pure pre-I/O argument check the tool body runs first. Eval-environment mocks run it in
            place of the body, so a mocked call rejects arguments with the live tool's own error.

    Returns:
        A decorator that returns a ``DecoratedToolFunction`` wrapping the function.

    Raises:
        InvalidDefinitionError: The arguments, signature or docstring do not form a valid tool.

    Example::

        @tool(auth="user", require_approval=True)
        async def send_email(to: str, subject: str, body: str) -> str:
            '''Send an email.

            Args:
                to: Recipient address.
                subject: Subject line.
                body: Plain-text body.
            '''
            ...
    """

    def decorator(func: Callable[P, R]) -> DecoratedToolFunction[P, R]:
        tool_name = name or func.__name__
        try:
            docstring_description, param_descriptions = parse_tool_docstring(inspect.getdoc(func) or "")
            tool_description = description if description is not None else docstring_description
            if not tool_description:
                raise ValueError("needs a description= argument or a docstring")
            tool_instance = Tool(
                name=tool_name,
                label=label,
                description=tool_description,
                func=func,
                tags=_validate_tool_tags(tags),
                group=group,
                icon=icon,
                icon_color=icon_color,
                icon_variant=icon_variant,
                param_descriptions=param_descriptions,
                approval_config=_process_approval_config(require_approval),
                pre_approval_check=pre_approval_check,
                timeline_source=timeline_source,
                show_prompt_to_user=show_prompt_to_user,
                show_in_timeline=show_in_timeline,
                show_in_panel=show_in_panel,
                evictable=evictable,
                cache=cache,
                client_dependencies=get_client_dependencies(func),
                integration_dependencies=normalize_tool_integration_dependencies(
                    integration_dependencies,
                    owner_label=f"Tool {tool_name!r}",
                ),
                connection_requirements=requires,
                operation=operation,
                targets=targets,
                directory_fields=directory_fields,
                auth=auth,
                supports_async=supports_async,
                async_execution=async_execution,
                concurrency=concurrency,
                parallel_safe=parallel_safe,
                side_effects=side_effects,
                conversation_local=conversation_local,
                runtime_visibility=runtime_visibility,
                requires_sub_agents=requires_sub_agents,
                required_artifacts=required_artifacts,
                required_skills=required_skills,
                requires_background_run=requires_background_run,
                approval_condition=approval_condition,
                automated_runs=automated_runs,
                progress_updates=progress_updates,
                argument_validator=argument_validator,
                timeout=timeout,
            )
            tool_registry.register_tool(tool_instance)
        except (ValueError, TypeError, MalformedSchemaError, docstring_parser.ParseError) as exc:
            raise InvalidDefinitionError("tool", tool_name, str(exc)) from exc

        return DecoratedToolFunction(func, tool_instance)

    return decorator


def _process_approval_config(require_approval: ApprovalConfigInput) -> ApprovalConfig | None:
    """Return the ``ApprovalConfig`` a ``require_approval`` argument declares, or ``None`` when it is ``False``."""
    if require_approval is False:
        return None

    if isinstance(require_approval, ApprovalConfig):
        return require_approval

    if isinstance(require_approval, dict):
        return ApprovalConfig(**require_approval)

    if require_approval is not True:
        raise TypeError(
            f"require_approval must be bool, ApprovalConfig, or dict; got {type(require_approval).__name__}"
        )

    return ApprovalConfig(enabled=True)


def _validate_tool_tags(tags: list[str] | None) -> list[str]:
    if tags is None:
        return []
    if not isinstance(tags, list):
        raise TypeError("tags must be a list of strings")
    validated: list[str] = []
    seen: set[str] = set()
    for index, tag in enumerate(tags):
        if not isinstance(tag, str):
            raise TypeError(f"tags[{index}] must be a string")
        if not tag:
            raise ValueError(f"tags[{index}] cannot be blank")
        if tag != tag.strip():
            raise ValueError(f"tags[{index}] cannot contain leading or trailing whitespace")
        if tag in seen:
            raise ValueError(f"tags contains duplicate value {tag!r}")
        seen.add(tag)
        validated.append(tag)
    return validated
