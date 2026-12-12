"""Configuration overrides one candidate runs with on top of its agent: Agent Lab drafts and evaluation candidates."""

from __future__ import annotations

from typing import Any, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    StrictStr,
    field_validator,
    model_serializer,
    model_validator,
)

from framework.llm.reasoning import ReasoningConfig
from framework.models.agent_runtime_settings import AgentRuntimeSettings
from framework.models.inline_prompt_block import InlinePromptBlock
from framework.models.proposed_setup import ProposedSetup
from framework.skills.draft import SkillDraftContent

CANDIDATE_RESOURCE_FIELDS = ("selected_tools", "skills", "artifacts", "prompt_blocks", "prompt_block_removals")
# The attempt override that is not a chat request setting: the candidate's ``RecordedSetup``.
SETUP_KEY = "setup"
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


class AgentLabEvaluatedOverrides(_CandidateResourceOverrides):
    """What an Agent Lab draft's evaluation attempt ran with; the attempt's own fields name the model."""

    runtime_overrides: EvaluationRuntimeOverrides = Field(default_factory=EvaluationRuntimeOverrides)


class ResourceChange(BaseModel):
    """What a candidate adds to and removes from what its agent has; an empty change keeps the agent's own."""

    model_config = ConfigDict(extra="forbid")

    add: list[StrictStr] = Field(
        default_factory=list, max_length=100, description="IDs of saved items the agent does not have."
    )
    remove: list[StrictStr] = Field(default_factory=list, max_length=100, description="IDs of items the agent has.")

    @model_validator(mode="after")
    def require_distinct_ids(self) -> Self:
        ids = [*self.add, *self.remove]
        if len(ids) != len(set(ids)):
            raise ValueError("Each ID may appear once, in either add or remove")
        return self


class SkillChange(ResourceChange):
    unsaved: list[SkillDraftContent] = Field(
        default_factory=list,
        max_length=20,
        description="Complete skills, files included, that exist only in this run. One with the name of a skill the "
        "agent has replaces it.",
    )

    @field_validator("unsaved")
    @classmethod
    def require_distinct_names(cls, value: list[SkillDraftContent]) -> list[SkillDraftContent]:
        if len({skill.name for skill in value}) != len(value):
            raise ValueError("Unsaved skills must have distinct names")
        return value


class PromptBlockChange(ResourceChange):
    unsaved: list[InlinePromptBlock] = Field(
        default_factory=list,
        max_length=50,
        description="Prompt blocks that exist only in this run. One with the name of a block the agent composes "
        "replaces it.",
    )


class ResourceChanges(BaseModel):
    """A candidate's changes to the resources assigned to its agent."""

    model_config = ConfigDict(extra="forbid")

    tools: ResourceChange = Field(default_factory=ResourceChange)
    skills: SkillChange = Field(default_factory=SkillChange)
    artifact_types: ResourceChange = Field(default_factory=ResourceChange)
    knowledge_bases: ResourceChange = Field(default_factory=ResourceChange)


class EvaluationCandidateOverrides(ResourceChanges):
    """What an evaluation candidate changes about the agent; ``model_id`` and ``reasoning`` choose the model."""

    prompt_blocks: PromptBlockChange = Field(default_factory=PromptBlockChange)
    runtime_overrides: EvaluationRuntimeOverrides = Field(default_factory=EvaluationRuntimeOverrides)

    def resource_changes(self) -> ResourceChanges:
        return ResourceChanges(**{field: getattr(self, field) for field in ResourceChanges.model_fields})


RunOverrides = EvaluationCandidateOverrides | AgentLabEvaluatedOverrides


class RecordedSetup(BaseModel):
    """A candidate's requested resource changes and, unless they only remove tools, the exact setup they resolved to
    and its definitions' identity. Removing tools runs, and saves, as the Agent Lab tool selection it also records."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    requested: ResourceChanges
    proposed: ProposedSetup | None
    fingerprint: StrictStr | None = Field(pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def require_identified_setup(self) -> Self:
        if (self.proposed is None) != (self.fingerprint is None):
            raise ValueError("A proposed setup is recorded with its fingerprint")
        return self


def recorded_setup(request_overrides: dict[str, Any] | None) -> RecordedSetup | None:
    """The setup an attempt runs its agent with, or ``None`` when it runs the agent's own resources."""
    value = None if request_overrides is None else request_overrides.get(SETUP_KEY)
    return None if value is None else RecordedSetup.model_validate(value)


def request_settings(request_overrides: dict[str, Any] | None) -> dict[str, Any]:
    """The attempt's overrides that are per-call chat request settings; an attempt without overrides has none."""
    if request_overrides is None:
        return {}
    return {key: value for key, value in request_overrides.items() if key != SETUP_KEY}


def candidate_resource_overrides(request_overrides: dict[str, Any]) -> CandidateConfigOverrides:
    """The resource and prompt selections of persisted per-call request settings, without runtime settings."""
    return CandidateConfigOverrides.model_validate(
        {key: request_overrides[key] for key in CANDIDATE_RESOURCE_FIELDS if key in request_overrides}
    )


def candidate_overrides_from_request(request_overrides: dict[str, Any] | None) -> RunOverrides | None:
    """Project an attempt's persisted overrides onto the contract its run was created with.

    The model and reasoning are the candidate's own fields, so they are not repeated here.
    """
    if request_overrides is None:
        return None
    runtime = {key: request_overrides[key] for key in AgentRuntimeSettings.model_fields if key in request_overrides}
    setup = recorded_setup(request_overrides)
    if setup is None and any(field in request_overrides for field in ("selected_tools", "skills", "artifacts")):
        selections = {key: request_overrides[key] for key in CANDIDATE_RESOURCE_FIELDS if key in request_overrides}
        return AgentLabEvaluatedOverrides.model_validate({**selections, "runtime_overrides": runtime})
    stored = candidate_resource_overrides(request_overrides)
    unsaved = [] if stored.prompt_blocks is None else stored.prompt_blocks
    removals = [] if stored.prompt_block_removals is None else stored.prompt_block_removals
    replaced = {block.name for block in unsaved}
    return EvaluationCandidateOverrides.model_validate(
        {
            **(setup.requested.model_dump() if setup is not None else {}),
            "prompt_blocks": {
                "add": setup.proposed.prompt_block_ids if setup is not None and setup.proposed is not None else [],
                "remove": [name for name in removals if name not in replaced],
                "unsaved": unsaved,
            },
            "runtime_overrides": runtime,
        }
    )
