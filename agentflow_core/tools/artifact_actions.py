"""Execute reviewed artifact actions against the active tenant tool registry."""

from __future__ import annotations

from contextlib import aclosing
from typing import Any

from agentflow_core.artifacts.action_metadata import (
    ARTIFACT_REVIEW_APPROVAL_SOURCE,
)
from agentflow_core.artifacts.specs import get_artifact_tool_action_config
from agentflow_core.artifacts.tool_action_execution import (
    ArtifactToolActionConfigurationError,
    ArtifactToolActionError,
    ArtifactToolExecutionError,
    ArtifactToolInputValidationError,
    ArtifactToolPreparationError,
    ArtifactToolUnavailableError,
    renew_artifact_tool_action_lease,
)
from agentflow_core.context.tool_context import get_auth_principal, get_knowledge_base_scope
from agentflow_core.database.base import ArtifactData
from agentflow_core.exceptions import ToolError
from agentflow_core.execution.runtime_context import RuntimeContext, ToolRuntimeContext
from agentflow_core.execution.tool_runtime import build_tool_runtime_context
from agentflow_core.memory_policy import MEMORY_TOOL_NAMES
from agentflow_core.models.events import USER_INTERACTION_EVENT_TYPES
from agentflow_core.models.executable import EventMetadata, EventType
from agentflow_core.security.redaction import redact_text
from agentflow_core.settings.run_preferences import load_run_memory_capabilities
from agentflow_core.tool_auth import require_tool_runtime_policy
from agentflow_core.tools.argument_locks import apply_locked_arguments, configured_locked_arguments
from agentflow_core.tools.registry import tool_registry
from agentflow_core.tools.tool import Tool
from agentflow_core.tools.tool_service import ToolService
from agentflow_core.utils.kwargs_utils import build_call_id

_MIN_LEASE_TIMEOUT_MARGIN_SECONDS = 60


async def execute_artifact_tool(
    *,
    artifact: ArtifactData,
    action_name: str,
    tool_name: str,
    arguments: dict[str, Any],
    tenant_id: str,
    user_id: str,
) -> Any:
    """Run a declared tool with artifact review as the explicit approval authority.

    This deliberately ignores per-agent assignment because the authenticated app
    owns the action. Tenant-global tool activation, tool auth, schema validation,
    client initialization, timeout, retry, and execution telemetry remain active.
    """
    config = get_artifact_tool_action_config(artifact.artifact_type, action_name)
    if config is None or tool_name not in config.tool_names:
        raise ArtifactToolActionConfigurationError(
            f"Tool {tool_name!r} is not declared for {artifact.artifact_type}.{action_name}"
        )

    try:
        persisted_tool = await ToolService.get_tool_by_name(tool_name)
    except Exception as exc:
        raise ArtifactToolPreparationError(f"Could not resolve tool {tool_name!r} for this tenant.") from exc
    if persisted_tool is None:
        raise ArtifactToolUnavailableError(f"Tool {tool_name!r} is not active for this tenant.")
    tool = tool_registry.get_tool(tool_name)
    if tool is None:
        raise ArtifactToolUnavailableError(f"Tool {tool_name!r} is not registered in this runtime.")
    tool = tool.with_catalog_id(persisted_tool.id)

    try:
        require_tool_runtime_policy(
            tool_name=tool.name,
            auth=tool.auth,
            supports_async=tool.supports_async,
            blocking=True,
        )
    except (TypeError, ValueError) as exc:
        raise ArtifactToolPreparationError(redact_text(str(exc), max_chars=500)) from exc
    if config.lease_timeout_seconds <= float(tool.timeout) + _MIN_LEASE_TIMEOUT_MARGIN_SECONDS:
        raise ArtifactToolActionConfigurationError(
            f"{artifact.artifact_type}.{action_name} lease_timeout_seconds must exceed tool {tool_name!r} "
            f"timeout by more than {_MIN_LEASE_TIMEOUT_MARGIN_SECONDS} seconds."
        )
    call_id = build_call_id("artifact_tool")
    try:
        memory_capabilities = await load_run_memory_capabilities(user_id, get_auth_principal())
    except Exception as exc:
        raise ArtifactToolPreparationError("Could not load the user's memory setting.") from exc
    # With memory off the memory tools are hidden, here as in agent runs.
    if not memory_capabilities["memory_enabled"] and tool_name in MEMORY_TOOL_NAMES:
        raise ArtifactToolUnavailableError(f"Tool {tool_name!r} is unavailable while memory is off.")
    try:
        runtime = build_tool_runtime_context(
            call_id=call_id,
            root_call_id=call_id,
            conversation_id=artifact.conversation_id,
            message_id=f"artifact_action:{artifact.id}:{action_name}",
            tenant_id=tenant_id,
            user_id=user_id,
            request_context=RuntimeContext(
                **memory_capabilities,
                knowledge_base_scope=get_knowledge_base_scope(),
                interactive_client=False,
                automated=False,
                origin_type="artifact_action",
                tool_approval_policies={"never": [tool_name]},
            ),
            arguments_from_user=True,
        )
    except Exception as exc:
        raise ArtifactToolPreparationError("Could not build artifact tool execution context.") from exc
    try:
        locked_arguments = configured_locked_arguments(tool, persisted_tool.configuration)
        tool.validate_parameters(apply_locked_arguments(tool.name, arguments, locked_arguments, runtime=runtime))
    except ValueError as exc:
        raise ArtifactToolPreparationError(redact_text(str(exc), max_chars=500)) from exc
    except ToolError as exc:
        raise ArtifactToolInputValidationError(
            redact_text(str(exc), max_chars=500),
            error_type=exc.error_type or type(exc).__name__,
        ) from exc

    try:
        artifact = await renew_artifact_tool_action_lease(artifact, config=config)
    except ArtifactToolActionError:
        raise
    except Exception as exc:
        raise ArtifactToolPreparationError("Could not renew the artifact action lease.") from exc

    metadata = EventMetadata(
        icon=tool.icon,
        display_name=tool.label or tool.name,
        description=tool.description,
        content_type=tool.inferred_content_type,
        show_prompt_to_user=False,
        show_in_timeline=False,
        show_in_panel=False,
        source_type=tool.timeline_source,
        additional_data={
            "approval_source": ARTIFACT_REVIEW_APPROVAL_SOURCE,
            "artifact_id": artifact.id,
            "artifact_type": artifact.artifact_type,
            "artifact_action": action_name,
            "tool_name": tool_name,
        },
    )

    return await _run_artifact_tool(
        tool,
        tool_name=tool_name,
        arguments=arguments,
        locked_arguments=locked_arguments,
        runtime=runtime,
        metadata=metadata,
        call_id=call_id,
    )


async def _run_artifact_tool(
    tool: Tool,
    *,
    tool_name: str,
    arguments: dict[str, Any],
    locked_arguments: dict[str, Any],
    runtime: ToolRuntimeContext,
    metadata: EventMetadata,
    call_id: str,
) -> Any:
    """Drive one prepared tool run to its terminal event and return its result, or raise the tool's error."""
    try:
        async with aclosing(
            tool.run(
                input=arguments,
                locked_arguments=locked_arguments,
                stream=False,
                runtime=runtime,
                metadata=metadata,
                approval_config_override=None,
            )
        ) as events:
            async for event in events:
                if event.type in USER_INTERACTION_EVENT_TYPES:
                    raise ArtifactToolExecutionError(
                        f"Artifact-reviewed tool {tool_name!r} attempted to start another approval interaction.",
                        error_type="UNEXPECTED_USER_INTERACTION",
                    )
                if event.call_id != call_id:
                    continue
                if event.type == EventType.ERROR:
                    raise _artifact_tool_error_event(event.content)
                if event.type == EventType.END:
                    if not isinstance(event.content, dict) or "result" not in event.content:
                        raise ArtifactToolExecutionError(
                            "Tool execution ended without a result.",
                            error_type="INVALID_RESULT",
                        )
                    return event.content["result"]
    except ArtifactToolActionError:
        raise
    except Exception as exc:
        message = str(exc)
        if not message or message.strip() != message:
            raise ArtifactToolExecutionError(
                "Tool execution raised an invalid exception contract.",
                error_type="INVALID_RESULT",
            ) from exc
        raise ArtifactToolExecutionError(
            redact_text(message, max_chars=500),
            error_type=type(exc).__name__,
        ) from exc

    raise ArtifactToolExecutionError("Tool execution ended without a terminal event.", error_type="INVALID_RESULT")


def _artifact_tool_error_event(content: Any) -> ArtifactToolExecutionError:
    """The execution error an ERROR event reports, or an INVALID_RESULT error when the event breaks its contract."""
    if not isinstance(content, dict):
        return ArtifactToolExecutionError(
            "Tool execution returned a non-object error event.",
            error_type="INVALID_RESULT",
        )
    message = content.get("error_message")
    error_type = content.get("error_type")
    if (
        not isinstance(message, str)
        or not message
        or message.strip() != message
        or not isinstance(error_type, str)
        or not error_type
        or error_type.strip() != error_type
    ):
        return ArtifactToolExecutionError(
            "Tool execution returned an invalid error event contract.",
            error_type="INVALID_RESULT",
        )
    return ArtifactToolExecutionError(redact_text(message, max_chars=500), error_type=error_type)
