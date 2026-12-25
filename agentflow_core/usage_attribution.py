"""Capture verified agent attribution before dispatch and history changes at settlement."""

from typing import Any

from agentflow_core.evals.attempt import verify_eval_attempt
from agentflow_core.evals.environments import EvalEnvironmentAttemptPhase
from agentflow_core.models.executable import ExecutionContext
from agentflow_core.observability.usage_context import get_agent_id, get_agent_name


async def verified_provider_attribution(context: Any | None) -> dict[str, str | None]:
    await verify_eval_attempt(EvalEnvironmentAttemptPhase.PROVIDER)
    # Capture before admission awaits: settlement/recovery must not consult a later ambient agent.
    return {"agent_id": resolve_usage_agent_id(context), "agent_name": resolve_usage_agent_name(context)}


def resolve_usage_agent_id(context: Any | None = None) -> str | None:
    context_agent_id = getattr(context, "agent_id", None)
    if context_agent_id:
        return str(context_agent_id)
    context_agent_name = getattr(context, "agent_name", None)
    if isinstance(context_agent_name, str) and context_agent_name.strip():
        return None
    metadata = getattr(context, "metadata", None)
    additional_data = getattr(metadata, "additional_data", None)
    if isinstance(additional_data, dict):
        if additional_data.get("agent_id"):
            return str(additional_data["agent_id"])
        agent_name = additional_data.get("agent_name")
        if isinstance(agent_name, str) and agent_name.strip():
            return None
    return get_agent_id()


def resolve_usage_agent_name(context: Any | None = None) -> str | None:
    context_agent_name = getattr(context, "agent_name", None)
    if isinstance(context_agent_name, str) and context_agent_name.strip():
        return context_agent_name.strip()

    metadata = getattr(context, "metadata", None)
    additional_data = getattr(metadata, "additional_data", None)
    if isinstance(additional_data, dict):
        agent_name = additional_data.get("agent_name")
        if isinstance(agent_name, str) and agent_name.strip():
            return agent_name.strip()
    # Mirrors ``resolve_usage_agent_id`` — when the LLM call's context
    # doesn't carry the name (which is the common path for Agent.run loops
    # whose ExecutionContext has no agent_name field), fall back to the
    # contextvar Agent.run sets at turn entry so sub-agent calls attribute
    # to the right agent in the cost dashboard.
    return get_agent_name()


def usage_event_metadata(*, metadata: dict[str, Any] | None, context: Any | None, success: bool) -> dict[str, Any]:
    if metadata is not None and type(metadata) is not dict:
        raise ValueError(f"record_llm_usage payload 'metadata' must be a dict, got {type(metadata).__name__}")
    event_metadata = dict(metadata) if metadata is not None else {}
    if isinstance(context, ExecutionContext):
        # A failed request leaves the rewrite for the request that follows it.
        history_rewrite = context.take_history_rewrite() if success else context.history_rewrite
        event_metadata["history_rewrite"] = (
            {"kind": history_rewrite.kind, "removed_tokens": history_rewrite.removed_tokens}
            if history_rewrite is not None
            else {"kind": "none", "removed_tokens": 0}
        )
    return event_metadata
