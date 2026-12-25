"""Shared argument, model and artifact helpers for panel-style model deliberation tools."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated, Any

from pydantic import Field

from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.artifacts.progress import ArtifactProgress, artifact_result_delta_payload
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.context.tool_context import get_tenant_id
from agentflow_core.database.connection import get_database
from agentflow_core.exceptions import ToolError
from agentflow_core.first_party.model_council.agent import MODEL_COUNCIL_AGENT_NAME
from agentflow_core.llm.council_models import (
    COUNCIL_SIZE_MAX,
    COUNCIL_SIZE_MIN,
    CouncilModels,
    WorkspaceDefaultCouncilModels,
)
from agentflow_core.llm.reasoning import ReasoningConfig, agent_turn_reasoning
from agentflow_core.llm.tenant_model_policy import TenantModelPolicyError
from agentflow_core.llm.tenant_resolution import resolve_tenant_model
from agentflow_core.tenant_models.tenant_llm_service import get_tenant_llm_service
from agentflow_core.tools.argument_locks import resolve_chat_model_argument
from agentflow_core.utils.validation import trimmed_str_or_none

PANEL_QUESTION_MAX_CHARS = 4000
PanelQuestion = Annotated[str, Field(max_length=PANEL_QUESTION_MAX_CHARS)]

_SEAT_WORKSPACE_DEFAULT = WorkspaceDefaultCouncilModels(size_argument="council_size")

PanelSize = Annotated[int, Field(ge=COUNCIL_SIZE_MIN, le=COUNCIL_SIZE_MAX)]
# The members' models in seat order; unset, the framework seats the workspace default council models.
PanelModels = Annotated[CouncilModels, _SEAT_WORKSPACE_DEFAULT]


@dataclass(frozen=True, slots=True)
class PanelModelSeating:
    """The models one panel call runs on."""

    # One model per member, in seat order; each is used exactly once.
    members: tuple[str, ...]
    # The Council Member agent's configured model: it casts the panel, directs speakers and writes the judgment.
    moderator: str
    # The Council Member agent's stored ``llm_config``, whose reasoning setting the moderator's calls send.
    moderator_config: Mapping[str, Any]

    def moderator_reasoning(self, max_tokens: int) -> ReasoningConfig:
        """The reasoning one moderator call with ``max_tokens`` sends, resolved as an agent turn resolves it: the
        agent's configured reasoning, else the moderator model's catalog default."""
        return agent_turn_reasoning({**self.moderator_config, "max_tokens": max_tokens}, self.moderator)


def _panel_model_error(message: str, *, tool_name: str) -> ToolError:
    return ToolError(message, tool_name=tool_name, is_retryable=False, error_type="VALIDATION_ERROR")


async def resolve_panel_models(
    models: list[str] | None, council_size: int | None, *, tool_name: str, panel_label: str
) -> PanelModelSeating:
    """Seat the panel's models and resolve its moderator model, refusing every model the tenant cannot run.

    ``models`` normally arrives filled: the framework seats the workspace default council models into a call that
    leaves it unset. It is ``None`` only when that seating was refused, which is repeated here to report why. A
    ``council_size`` that differs from ``len(models)`` is refused. A seated model the workspace cannot run is refused
    with :class:`~framework.tools.argument_locks.ModelArgumentUnavailableError`, which a workspace lock on ``models``
    readdresses to the admin. No model is skipped or replaced.
    """
    tenant_id = get_tenant_id()
    if tenant_id is None:
        raise ToolError("A tenant is required to seat panel models.", tool_name=tool_name, error_type="MISSING_CONTEXT")
    policy = await get_tenant_llm_service().get_model_policy(tenant_id)
    if models is None:
        try:
            members = _SEAT_WORKSPACE_DEFAULT.seat(policy.default_council_models, {"council_size": council_size})
        except ValueError as error:
            raise _panel_model_error(str(error), tool_name=tool_name) from error
    else:
        if council_size is not None and council_size != len(models):
            raise _panel_model_error(
                f"council_size {council_size} does not match the {len(models)} models given; omit council_size "
                "to seat one member per model.",
                tool_name=tool_name,
            )
        members = list(models)
    for model in members:
        await resolve_chat_model_argument(
            model, argument="models", tool_name=tool_name, purpose=f"sit on the {panel_label}"
        )

    council_agent = await AgentDefinitionStore(await get_database()).get_agent_by_name(MODEL_COUNCIL_AGENT_NAME)
    if council_agent is None:
        raise RuntimeError(f"The {MODEL_COUNCIL_AGENT_NAME} agent is not available in this tenant.")
    configured = council_agent.llm_config.get("model")
    try:
        moderator = await resolve_tenant_model(
            tenant_id,
            configured,
            task=f"the {panel_label} moderator",
            allow_fallback=configured is None,
            require_json_schema=True,
            effective_policy=policy,
        )
    except TenantModelPolicyError as error:
        reason = (
            f"its Council Member agent's model '{configured}' is unavailable"
            if configured is not None
            else "its Council Member agent has no model set and no enabled model can moderate it"
        )
        raise ToolError(
            f"The {panel_label} cannot run: {reason}: {error}",
            tool_name=tool_name,
            is_retryable=False,
            error_type="MODERATOR_MODEL_UNAVAILABLE",
        ) from error
    return PanelModelSeating(
        members=tuple(members), moderator=moderator.model, moderator_config=council_agent.llm_config
    )


def _require_panel_question(question: str, *, tool_name: str) -> str:
    trimmed = trimmed_str_or_none(question)
    if trimmed is None:
        raise ToolError("question is required.", tool_name=tool_name)
    return trimmed


def _require_panel_int_bound(value: int, *, field_name: str, lo: int, hi: int, tool_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ToolError(f"{field_name} must be an integer.", tool_name=tool_name)
    if value < lo or value > hi:
        raise ToolError(f"{field_name} must be between {lo} and {hi}.", tool_name=tool_name)
    return value


def _require_panel_deliberation_style(
    value: str,
    *,
    deliberation_styles: tuple[str, ...],
    tool_name: str,
) -> str:
    if not isinstance(value, str) or value not in deliberation_styles:
        allowed = ", ".join(deliberation_styles)
        raise ToolError(
            f"deliberation_style must be one of: {allowed}.",
            tool_name=tool_name,
            error_type="INVALID_DELIBERATION_STYLE",
        )
    return value


def model_panel_progress(
    artifact_type: str,
    artifact_id: str,
    phase: str,
    *,
    status_label: str,
) -> ArtifactProgress:
    """Build an ``ArtifactProgress`` delta that preserves the visible status line."""
    return ArtifactProgress(
        artifact_id=artifact_id,
        artifact_type=artifact_type,
        phase=phase,
        status=status_label,
    )


def model_panel_result_delta(
    artifact_type: str,
    artifact_id: str,
    content: dict[str, Any],
    *,
    state: dict[str, Any],
    conversation_id: str,
    artifact: Any | None = None,
) -> dict[str, Any]:
    """Build an artifact result delta for live cache synchronization."""
    return artifact_result_delta_payload(
        artifact=artifact,
        artifact_id=artifact_id,
        artifact_type=artifact_type,
        conversation_id=conversation_id,
        content=content,
        state=state,
    )


async def update_model_panel_artifact(
    artifact_id: str,
    content: dict[str, Any],
    message_id: str,
) -> Any:
    artifact = await ArtifactService.update_artifact_content(
        artifact_id=artifact_id,
        content=content,
        updated_by_part_id=message_id,
    )
    if artifact is None:
        raise RuntimeError(f"Artifact {artifact_id} disappeared while updating content")
    return artifact


async def complete_model_panel_artifact(
    artifact_id: str,
    content: dict[str, Any],
    message_id: str,
) -> Any:
    """Persist a successful terminal artifact state or fail the tool."""
    return await mark_model_panel_state(
        artifact_id,
        content,
        message_id,
        stream_status="complete",
    )


async def mark_model_panel_state(
    artifact_id: str,
    content: dict[str, Any],
    message_id: str,
    *,
    stream_status: str,
) -> Any:
    """Persist terminal content and state or fail the tool."""
    await update_model_panel_artifact(artifact_id, content, message_id)
    artifact = await ArtifactService.update_artifact_state(
        artifact_id=artifact_id,
        state={"stream_status": stream_status},
    )
    if artifact is None:
        raise RuntimeError(f"Artifact {artifact_id} disappeared while marking it {stream_status}")
    return artifact
