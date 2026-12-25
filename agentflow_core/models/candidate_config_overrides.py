"""Configuration overrides one candidate runs with on top of its agent: Agent Lab drafts and evaluation candidates."""

from __future__ import annotations

from typing import Any, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    SerializerFunctionWrapHandler,
    StrictInt,
    StrictStr,
    field_validator,
    model_serializer,
    model_validator,
)

from agentflow_core.llm.reasoning import ReasoningConfig
from agentflow_core.models.agent_runtime_settings import AgentRuntimeSettings
from agentflow_core.models.proposed_setup import ProposedSetup
from agentflow_core.skills.draft import SkillDraftContent
from agentflow_core.utils.inline_prompt_block import InlinePromptBlock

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
    """An Agent Lab draft's configuration: runtime settings, including model and reasoning, plus selections.

    ``resource_changes`` adds tools, skills, artifact types, knowledge bases and guardrails the agent does not have,
    removes ones it has, or reconfigures its guardrails; the draft's lane runs the agent as if they were saved.
    """

    runtime_overrides: CandidateRuntimeOverrides = Field(default_factory=CandidateRuntimeOverrides)
    resource_changes: ResourceChanges | None = Field(
        default=None,
        description="What the draft adds to and removes from its agent. selected_tools, skills and artifacts then "
        "choose among the agent's resources with these changes made, keeping every tool, saved skill and artifact "
        "type they add and none they remove.",
    )

    def runtime_values(self) -> dict[str, Any]:
        """The runtime settings the draft states, as JSON; ``reasoning`` without its unset fields."""
        return self.runtime_overrides.model_dump(mode="json")

    def change_values(self) -> dict[str, Any]:
        """Each configured value a proposal change may name: runtime settings, selections and resource changes."""
        values = {
            **self.runtime_values(),
            **{path: value for path, value in self.resource_values().items() if value is not None},
        }
        if self.resource_changes is not None:
            values["resource_changes"] = self.resource_changes.model_dump(mode="json")
        return values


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


class ProposedGuardrailSettings(BaseModel):
    """A guardrail instance's settings, all required, as the agent guardrail route takes them.

    Their values are checked, and a changed model or policy probed, when the change is resolved, as that route does.
    """

    model_config = ConfigDict(extra="forbid")

    policy: StrictStr | None
    replacement_message: StrictStr
    model: StrictStr | None
    config: dict[str, JsonValue]
    cadence: StrictStr
    check_every_n_messages: StrictInt
    on_violation: StrictStr


class ProposedGuardrail(BaseModel):
    """One guardrail a candidate assigns: the catalog's settings for one the agent lacks, or ``settings``."""

    model_config = ConfigDict(extra="forbid")

    id: StrictStr = Field(min_length=1, max_length=64, pattern=r"^\S+$", description="The guardrail's slug.")
    settings: ProposedGuardrailSettings | None = Field(
        default=None,
        description="The instance's settings. Omitted, an assigned guardrail keeps its settings and a new one takes "
        "the catalog's.",
    )


class ProposedGuardrailChange(BaseModel):
    """Guardrails a candidate assigns or reconfigures, and guardrails it removes from its agent."""

    model_config = ConfigDict(extra="forbid")

    assign: list[ProposedGuardrail] = Field(default_factory=list, max_length=50)
    remove: list[StrictStr] = Field(default_factory=list, max_length=50, description="Slugs of guardrails it has.")

    @model_validator(mode="after")
    def require_distinct_ids(self) -> Self:
        ids = [*(guardrail.id for guardrail in self.assign), *self.remove]
        if len(ids) != len(set(ids)):
            raise ValueError("Each guardrail may appear once, in either assign or remove")
        return self


class ResourceChanges(BaseModel):
    """A candidate's changes to the resources and guardrails assigned to its agent."""

    model_config = ConfigDict(extra="forbid")

    tools: ResourceChange = Field(default_factory=ResourceChange)
    skills: SkillChange = Field(default_factory=SkillChange)
    artifact_types: ResourceChange = Field(default_factory=ResourceChange)
    knowledge_bases: ResourceChange = Field(default_factory=ResourceChange)
    guardrails: ProposedGuardrailChange = Field(default_factory=ProposedGuardrailChange)

    def followed_by(self, later: ResourceChanges) -> ResourceChanges:
        """These changes with ``later`` made after them, as one set of changes to the same agent.

        ``later`` may add back what these remove and remove what these add, which cancels the earlier change; its
        unsaved skills replace these unsaved skills of the same name, and its guardrail assignments replace these
        assignments of the same guardrail. A ``ValueError`` names what ``later`` adds or removes again, and the
        guardrails it removes that these assign, whose saved state these changes no longer show.
        """
        repeated: list[str] = []

        def combined(label: str, earlier: ResourceChange, then: ResourceChange) -> dict[str, list[str]]:
            if again := sorted({*earlier.add} & {*then.add} | {*earlier.remove} & {*then.remove}):
                repeated.append(f"{label} {again}")
            return {
                "add": [
                    *(i for i in earlier.add if i not in then.remove),
                    *(i for i in then.add if i not in earlier.remove),
                ],
                "remove": [
                    *(i for i in earlier.remove if i not in then.add),
                    *(i for i in then.remove if i not in earlier.add),
                ],
            }

        earlier_guardrails, then_guardrails = self.guardrails, later.guardrails
        assigned = {guardrail.id for guardrail in earlier_guardrails.assign}
        if again := sorted({*then_guardrails.remove} & (assigned | {*earlier_guardrails.remove})):
            repeated.append(f"guardrails {again}")
        reassigned = {guardrail.id for guardrail in then_guardrails.assign}
        unsaved = {skill.name: skill for skill in [*self.skills.unsaved, *later.skills.unsaved]}
        kinds = {
            "tools": combined("tools", self.tools, later.tools),
            "skills": {**combined("skills", self.skills, later.skills), "unsaved": list(unsaved.values())},
            "artifact_types": combined("artifact types", self.artifact_types, later.artifact_types),
            "knowledge_bases": combined("knowledge bases", self.knowledge_bases, later.knowledge_bases),
        }
        if repeated:
            raise ValueError("The draft changes again what the setup it builds on changes: " + "; ".join(repeated))
        return ResourceChanges.model_validate(
            {
                **kinds,
                "guardrails": {
                    "assign": [
                        *(g for g in earlier_guardrails.assign if g.id not in reassigned),
                        *then_guardrails.assign,
                    ],
                    "remove": [
                        *(slug for slug in earlier_guardrails.remove if slug not in reassigned),
                        *then_guardrails.remove,
                    ],
                },
            }
        )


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


CandidateConfigOverrides.model_rebuild()
