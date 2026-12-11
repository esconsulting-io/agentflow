"""Configuration overrides one candidate runs with on top of its agent: Agent Lab drafts and evaluation candidates."""

from __future__ import annotations

from typing import Any

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    StrictStr,
    field_validator,
    model_serializer,
)

from framework.llm.reasoning import ReasoningConfig
from framework.models.agent_runtime_settings import AgentRuntimeSettings
from framework.models.inline_prompt_block import InlinePromptBlock

CANDIDATE_RESOURCE_FIELDS = ("selected_tools", "skills", "artifacts", "prompt_blocks", "prompt_block_removals")
CANDIDATE_PROMPT_LIST_FIELDS = frozenset({"prompt_blocks", "prompt_block_removals"})


def prompt_block_value(value: Any) -> dict[str, Any]:
    """The canonical JSON form of one inline prompt block: validated, with unset optional fields omitted."""
    block = value if isinstance(value, InlinePromptBlock) else InlinePromptBlock.model_validate(value)
    return block.model_dump(mode="json", exclude_none=True)


class _StatedRuntimeSettings(AgentRuntimeSettings):
    """Serializes only the settings the configuration states; an omitted setting inherits the agent's value.

    The serializer has no return annotation, so the JSON schema stays the model's own.
    """

    @model_serializer(mode="wrap")
    def _stated_settings(self, handler: SerializerFunctionWrapHandler):
        stated = {key: value for key, value in handler(self).items() if key in self.model_fields_set}
        if isinstance(stated.get("reasoning"), dict):
            stated["reasoning"] = {key: value for key, value in stated["reasoning"].items() if value is not None}
        return stated


class EvaluationRuntimeOverrides(_StatedRuntimeSettings):
    """Runtime settings of an evaluation candidate, whose own ``model_id`` and ``reasoning`` choose the model."""


class CandidateRuntimeOverrides(_StatedRuntimeSettings):
    """Runtime settings of an Agent Lab draft, which may also choose the model and its reasoning."""

    model: StrictStr | None = None
    reasoning: ReasoningConfig | None = None


class _CandidateResourceOverrides(BaseModel):
    """Resource and prompt selections applied to the candidate's agent.

    ``selected_tools``, ``skills`` and ``artifacts`` replace the agent's selection with IDs already
    available to it; ``prompt_blocks`` adds inline blocks and ``prompt_block_removals`` drops assigned
    block IDs from its composition. ``None`` keeps the agent's current value.
    """

    model_config = ConfigDict(extra="forbid")

    selected_tools: list[str] | None = Field(default=None, max_length=100)
    skills: list[str] | None = Field(default=None, max_length=100)
    artifacts: list[str] | None = Field(default=None, max_length=100)
    prompt_blocks: list[InlinePromptBlock] | None = Field(default=None, max_length=50)
    prompt_block_removals: list[str] | None = Field(default=None, max_length=100)

    @field_validator("prompt_block_removals")
    @classmethod
    def validate_prompt_block_removals(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        if len(value) != len(set(value)):
            raise ValueError("prompt block removals must be unique")
        return value

    def resource_values(self) -> dict[str, Any]:
        """The selections as per-call request settings; prompt blocks in their canonical JSON form."""
        values = {field: getattr(self, field) for field in CANDIDATE_RESOURCE_FIELDS}
        if self.prompt_blocks is not None:
            values["prompt_blocks"] = [prompt_block_value(block) for block in self.prompt_blocks]
        return values


class CandidateConfigOverrides(_CandidateResourceOverrides):
    """An Agent Lab draft's configuration: runtime settings, including model and reasoning, plus selections."""

    runtime_overrides: CandidateRuntimeOverrides = Field(default_factory=CandidateRuntimeOverrides)

    def runtime_values(self) -> dict[str, Any]:
        """The runtime settings the draft states, as JSON; ``reasoning`` without its unset fields."""
        return self.runtime_overrides.model_dump(mode="json")


class EvaluationCandidateOverrides(_CandidateResourceOverrides):
    """An evaluation candidate's configuration; the candidate's ``model_id`` and ``reasoning`` choose the model."""

    runtime_overrides: EvaluationRuntimeOverrides = Field(default_factory=EvaluationRuntimeOverrides)


def candidate_resource_overrides(request_overrides: dict[str, Any]) -> CandidateConfigOverrides:
    """The resource and prompt selections of persisted per-call request settings, without runtime settings."""
    return CandidateConfigOverrides.model_validate(
        {key: request_overrides[key] for key in CANDIDATE_RESOURCE_FIELDS if key in request_overrides}
    )


def candidate_overrides_from_request(request_overrides: dict[str, Any] | None) -> EvaluationCandidateOverrides | None:
    """Project a candidate's persisted per-call request settings onto the evaluation override contract.

    The model and reasoning are the candidate's own fields, so they are not repeated here.
    """
    if request_overrides is None:
        return None
    return EvaluationCandidateOverrides.model_validate(
        {
            **{key: request_overrides[key] for key in CANDIDATE_RESOURCE_FIELDS if key in request_overrides},
            "runtime_overrides": {
                key: request_overrides[key] for key in AgentRuntimeSettings.model_fields if key in request_overrides
            },
        }
    )
