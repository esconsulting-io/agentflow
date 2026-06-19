"""
Planning capability tool for agents.

Uses @tool decorator and shared LLM service for clean, consistent execution.
"""

from collections.abc import AsyncGenerator
import contextlib
from typing import Annotated, Any
import uuid

from pydantic import Field

from config.settings import DEFAULT_PLANNING_LLM_CONFIG
from framework import tool
from framework.context.tool_context import get_tenant_id
from framework.exceptions import ToolError
from framework.llm.litellm_service import LiteLLMService
from framework.llm.response_formats import strict_json_schema
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import StepStatus
from framework.models.core_models import LLMParams
from framework.prompts.templates import PLANNING_PROMPT
from framework.prompts.utils import format_conversation_history
from framework.services.artifact_service import ArtifactService
from framework.services.service_registry import ServiceRegistry
from framework.tools.streamed_artifact import StreamedJsonArtifactResult, stream_json_artifact_from_chat_completion
from framework.utils.serialization import safe_json_loads
from tools.internal.plan_contract import (
    PLAN_ARTIFACT_TYPE,
    PLAN_STEP_ID_PATTERN,
    PLAN_STEP_KEYS,
    PLAN_VERSION,
    is_plan_steps_payload,
    plan_step_id,
)

logger = get_logger()

_PLAN_STATUS_CANCELLED = "Planning cancelled"
_PLAN_STATUS_ERROR = "Planning failed"
MAX_PLANNING_QUERY_CHARS = 8000
PlanningQuery = Annotated[str, Field(min_length=1, max_length=MAX_PLANNING_QUERY_CHARS)]


def _plan_content(plan_uuid: str, query: str, steps: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "plan_uuid": plan_uuid,
        "version": PLAN_VERSION,
        "original_query": query,
        "steps": steps,
    }


def _plan_artifact_content(artifact: Any) -> dict[str, Any]:
    content = getattr(artifact, "content", None)
    return content if isinstance(content, dict) else {}


def _plan_artifact_state(artifact: Any) -> dict[str, Any]:
    state = getattr(artifact, "state", None)
    return state if isinstance(state, dict) else {}


def _plan_reference_steps(artifact: Any) -> list[dict[str, Any]]:
    steps = _plan_artifact_content(artifact).get("steps")
    if not isinstance(steps, list) or not steps:
        return []
    return steps if is_plan_steps_payload(steps) else []


def _is_reference_plan_artifact(artifact: Any) -> bool:
    if getattr(artifact, "artifact_type", None) != PLAN_ARTIFACT_TYPE:
        return False
    state = _plan_artifact_state(artifact)
    if state.get("stream_status") in {"error", "cancelled"}:
        return False
    return bool(_plan_reference_steps(artifact))


def _planning_response_format(plan_uuid: str, query: str) -> dict[str, Any]:
    return strict_json_schema(
        "planning_result",
        {
            "plan_uuid": {"type": "string", "enum": [plan_uuid]},
            "version": {"type": "integer", "enum": [PLAN_VERSION]},
            "original_query": {"type": "string", "enum": [query]},
            "steps": {
                "type": "array",
                "minItems": 1,
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string", "pattern": PLAN_STEP_ID_PATTERN},
                        "content": {"type": "string", "minLength": 1},
                        "status": {"type": "string", "enum": [StepStatus.PENDING.value]},
                        "order": {"type": "integer", "minimum": 0},
                    },
                    "required": ["id", "content", "status", "order"],
                    "additionalProperties": False,
                },
            },
        },
        ["plan_uuid", "version", "original_query", "steps"],
    )


def _validate_final_plan_payload(result_data: dict[str, Any], *, plan_uuid: str, query: str) -> dict[str, Any]:
    if set(result_data) != {"plan_uuid", "version", "original_query", "steps"}:
        raise ToolError("planning response contained unexpected fields", tool_name="planning")
    if result_data.get("plan_uuid") != plan_uuid:
        raise ToolError("planning response used the wrong plan_uuid", tool_name="planning")
    if result_data.get("version") != PLAN_VERSION:
        raise ToolError("planning response used the wrong plan version", tool_name="planning")
    if result_data.get("original_query") != query:
        raise ToolError("planning response used the wrong original_query", tool_name="planning")

    raw_steps = result_data.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        raise ToolError("planning response must contain a non-empty steps array", tool_name="planning")

    steps: list[dict[str, Any]] = []
    seen_step_ids: set[str] = set()
    for i, step in enumerate(raw_steps):
        expected_id = plan_step_id(i)
        if not isinstance(step, dict):
            raise ToolError("planning response steps must be objects", tool_name="planning")
        if set(step) != PLAN_STEP_KEYS:
            raise ToolError("planning response steps contained unexpected fields", tool_name="planning")
        content = step.get("content")
        if not isinstance(content, str) or not content.strip():
            raise ToolError("planning response steps must include non-empty content", tool_name="planning")
        if step.get("id") != expected_id:
            raise ToolError(f"planning response step {i + 1} must use id {expected_id}", tool_name="planning")
        if expected_id in seen_step_ids:
            raise ToolError(f"planning response step {expected_id} was duplicated", tool_name="planning")
        if step.get("status") != StepStatus.PENDING.value:
            raise ToolError("planning response step status must be pending", tool_name="planning")
        if step.get("order") != i:
            raise ToolError(f"planning response step {expected_id} must use order {i}", tool_name="planning")
        seen_step_ids.add(expected_id)
        steps.append(
            {
                "id": expected_id,
                "content": content.strip(),
                "status": StepStatus.PENDING.value,
                "order": i,
            }
        )

    return _plan_content(plan_uuid, query, steps)


@tool(
    agent=["MainAgent"],
    label="Create Plan",
    tags=["planning", "capability"],
    group="Agent Capabilities",
    icon="queue_list",
)
async def planning(
    query: PlanningQuery,
    conversation_history: list[dict] | None = None,
    **kwargs,  # Framework-injected context
) -> AsyncGenerator[Any, None]:
    """
    Generate a structured plan for complex queries with detailed progress tracking.

    Creates living plans with unique UUIDs that can be modified using the update_plan tool.
    Plans persist across conversation turns and can evolve as requirements change.

    Returns plan with UUID for future reference and updates.

    Args:
        query: The user request to plan. The generated plan returns deterministic
            step IDs in `step_n` format (e.g. `step_1`, `step_2`) so `update_plan`
            can target steps deterministically.
        conversation_history: Optional recent conversation history for context.
    """
    if not isinstance(query, str) or not query.strip() or len(query.strip()) > MAX_PLANNING_QUERY_CHARS:
        raise ToolError(
            f"query must be a non-empty string no longer than {MAX_PLANNING_QUERY_CHARS} characters.",
            tool_name="planning",
        )
    query = query.strip()

    conversation_id = kwargs.get("conversation_id")
    if not isinstance(conversation_id, str) or not conversation_id:
        raise ToolError("planning requires conversation_id to persist plan artifacts", tool_name="planning")
    message_id = kwargs.get("message_id")
    if not isinstance(message_id, str) or not message_id:
        raise ToolError("planning requires message_id to persist plan artifacts", tool_name="planning")

    # Get shared LLM service
    llm_service = ServiceRegistry.get("llm_service", LiteLLMService)

    # Use default planning LLM config
    llm_config = DEFAULT_PLANNING_LLM_CONFIG.copy()

    # Prepare conversation context
    conversation_text = ""
    if conversation_history:
        conversation_text = format_conversation_history(conversation_history[-5:])  # Last 5 messages

    # Prepare plan context for LLM (hidden from user but visible to LLM)
    plan_context = ""
    artifacts = await ArtifactService.get_artifacts_by_conversation(conversation_id)
    existing_plans = [a for a in artifacts if _is_reference_plan_artifact(a)]
    if existing_plans:
        plan_context = "\n\nEXISTING ACTIVE PLANS (for reference only - do not display to user):\n"
        for artifact in existing_plans[-3:]:
            content = _plan_artifact_content(artifact)
            existing_plan_uuid = content.get("plan_uuid")
            if not isinstance(existing_plan_uuid, str) or not existing_plan_uuid:
                existing_plan_uuid = artifact.id
            original_query = content.get("original_query")
            if not isinstance(original_query, str):
                original_query = ""
            steps = _plan_reference_steps(artifact)
            completed_steps = sum(1 for step in steps if step.get("status") == "completed")
            progress = (completed_steps / len(steps)) * 100.0 if steps else 0.0

            plan_context += f"Plan UUID: {existing_plan_uuid}\n"
            plan_context += f"Original Query: {original_query}\n"
            plan_context += f"Progress: {progress:.1f}% complete\n"
            plan_context += "Current Steps:\n"
            for step in steps:
                status = step.get("status")
                status_icon = "✅" if status == "completed" else "⏳" if status == "in_progress" else "⬜"
                plan_context += f"  {status_icon} {step.get('content', '')}\n"
            plan_context += "\n"

    plan_uuid = str(uuid.uuid4())

    # Apply LLM config override from tool context if provided
    llm_config_override = kwargs.get("_context", {}).get("llm_config_override")
    if llm_config_override:
        logger.debug(f"Applying LLM config override to planning: {llm_config_override}")
        llm_config.update(llm_config_override)

    llm_config["response_format"] = _planning_response_format(plan_uuid, query)

    # Prepare LLM messages
    planning_task_description = (
        "User Query to plan for:\n"
        f"{query}\n\n"
        f"Plan UUID: {plan_uuid}\n"
        "Plan version: 1\n"
        f"Original query: {query}\n\n"
        f"Conversation History:\n{conversation_text}{plan_context}"
    )
    user_content = planning_task_description + "\n\n" + PLANNING_PROMPT

    messages = [
        {"role": "user", "content": user_content},
    ]

    # Create LLM call params. The tool streams the private LLM output through
    # the shared tool-owned artifact lifecycle.
    params = LLMParams.from_config(config=llm_config, messages=messages, stream=True)

    def validate_plan_response_content(response_content: str) -> dict[str, Any]:
        result_data = safe_json_loads(response_content)
        if not result_data or not isinstance(result_data, dict):
            raise ToolError("planning response was not a valid JSON object", tool_name="planning")
        return _validate_final_plan_payload(result_data, plan_uuid=plan_uuid, query=query)

    stream = await llm_service.create_chat_completion(
        messages=params.messages,
        model=params.model,
        temperature=params.temperature,
        response_format=params.response_format,
        stream=True,
        reasoning_effort=kwargs.get("reasoning_effort"),
        tenant_id=get_tenant_id(),
        model_use_case="planning",
    )

    streamed_artifact = stream_json_artifact_from_chat_completion(
        stream,
        artifact_type=PLAN_ARTIFACT_TYPE,
        conversation_id=conversation_id,
        message_id=message_id,
        tool_name="planning",
        validate_response_content=validate_plan_response_content,
        cancelled_status_label=_PLAN_STATUS_CANCELLED,
        error_status_label=_PLAN_STATUS_ERROR,
    )
    async with contextlib.aclosing(streamed_artifact):
        async for item in streamed_artifact:
            if not isinstance(item, StreamedJsonArtifactResult):
                yield item
                continue

            tool_result = {
                "artifact_id": item.artifact_id,
                "artifact_type": PLAN_ARTIFACT_TYPE,
                "plan_uuid": plan_uuid,
                "version": PLAN_VERSION,
                "steps": item.content["steps"],
            }

            logger.debug(
                f"Created plan artifact {item.artifact_id} for plan_uuid {plan_uuid}",
            )
            yield tool_result
