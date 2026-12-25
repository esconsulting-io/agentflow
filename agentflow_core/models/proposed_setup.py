"""A setup one evaluated agent runs with instead of its saved one; never a catalog grant."""

from __future__ import annotations

from functools import cached_property
from uuid import NAMESPACE_URL, uuid5

from pydantic import BaseModel, ConfigDict, Field, StrictStr

from agentflow_core.skills.draft import SkillDraftContent
from agentflow_core.utils.canonical_json import sorted_json_sha256
from agentflow_core.utils.json_types import JsonObject


class AssignmentChange(BaseModel):
    """One assignment table's difference from the saved agent: complete new or changed rows, and removed ids."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    rows: list[JsonObject] = Field(default_factory=list)
    removed: list[StrictStr] = Field(default_factory=list)


class ProposedSetup(BaseModel):
    """The evaluated agent's proposed assignments, unsaved skills and added prompt blocks."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    agent_id: StrictStr = Field(min_length=1, max_length=255)
    changes: dict[StrictStr, AssignmentChange] = Field(default_factory=dict)
    unsaved_skills: list[SkillDraftContent] = Field(default_factory=list)
    prompt_block_ids: list[StrictStr] = Field(default_factory=list)

    @cached_property
    def sha256(self) -> str:
        return sorted_json_sha256(self.model_dump(mode="json"))

    @cached_property
    def skills(self) -> dict[str, SkillDraftContent]:
        """Unsaved skills by the id this run knows them by."""
        return {unsaved_skill_id(self.agent_id, skill): skill for skill in self.unsaved_skills}


def unsaved_skill_id(agent_id: str, definition: SkillDraftContent) -> str:
    digest = sorted_json_sha256(definition.model_dump(mode="json"))
    return str(uuid5(NAMESPACE_URL, f"agentflow:unsaved-skill:{agent_id}:{digest}"))
