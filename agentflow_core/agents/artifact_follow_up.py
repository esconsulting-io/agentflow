"""Run agent follow-ups from a queued artifact action."""

from __future__ import annotations

from typing import Any

from agentflow_core.agents.root_agent_follow_up_service import trigger_agent_follow_up
from agentflow_core.artifacts.follow_up import (
    ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY,
    ArtifactActionFollowUp,
    artifact_action_follow_up_call_id,
    artifact_action_follow_up_display,
    build_artifact_action_follow_up_prompt,
)
from agentflow_core.context.tool_context import get_user_id
from agentflow_core.execution.runtime_context import AgentInvocationMode, RuntimeContext
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.knowledge_scope import KnowledgeBaseScopeProjection
from agentflow_core.settings.run_preferences import load_follow_up_memory_capabilities

logger = get_logger()


async def trigger_artifact_action_follow_up(
    *,
    conversation_id: str,
    artifact_id: str,
    artifact_type: str,
    label: str,
    action_name: str,
    event_id: str,
    artifact_action_part_id: str,
    summary: dict[str, Any],
    seed_part_id: str,
    knowledge_base_scope: KnowledgeBaseScopeProjection | None = None,
) -> ArtifactActionFollowUp:
    """Queue a hidden root-agent follow-up for an artifact action.

    The action context is already persisted before this function is queued. The
    prompt is still self-contained because Responses API chaining may send only
    the latest user message rather than replaying every system-event part.
    """
    prompt = build_artifact_action_follow_up_prompt(
        artifact_id=artifact_id,
        artifact_type=artifact_type,
        label=label,
        action_name=action_name,
        event_id=event_id,
        artifact_action_part_id=artifact_action_part_id,
        summary=summary,
    )
    run_user_id = get_user_id()
    request_context = RuntimeContext(
        agent_invocation_mode=AgentInvocationMode.DIRECT,
        knowledge_base_scope=knowledge_base_scope,
        **await load_follow_up_memory_capabilities(conversation_id, run_user_id),
    )
    result = await trigger_agent_follow_up(
        conversation_id=conversation_id,
        prompt=prompt,
        seed_part_id=seed_part_id,
        trigger_type="artifact_action_follow_up",
        trigger_display=artifact_action_follow_up_display(label=label, action_name=action_name),
        call_id_prefix="artifact_follow_up",
        root_call_id=artifact_action_follow_up_call_id(
            artifact_id=artifact_id,
            action_name=action_name,
            event_id=event_id,
        ),
        extra_metadata={
            "fully_hidden": True,
            "artifact_id": artifact_id,
            "artifact_type": artifact_type,
            "action_name": action_name,
            "event_id": event_id,
            ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY: artifact_action_part_id,
        },
        run_on_incomplete_duplicate_seed=True,
        background=True,
        run_kwargs={"request_context": request_context},
    )
    if result.failed:
        logger.error(
            "Artifact action follow-up run failed",
            event="artifact.follow_up.run_failed",
            data={
                "conversation_id": conversation_id,
                "artifact_id": artifact_id,
                "artifact_type": artifact_type,
                "action_name": action_name,
                "event_id": event_id,
                "error": result.error,
            },
        )
    return ArtifactActionFollowUp(
        seed_part_id=result.seed_part_id,
        skipped=result.skipped,
        error=result.error,
    )
