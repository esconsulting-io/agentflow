"""Reviewable catalog definitions and their transactional creation receipts."""

from dataclasses import dataclass
from typing import Any, Literal, cast

from pydantic import BaseModel, ConfigDict, JsonValue, field_validator, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.artifacts.state_models import ArtifactStreamStatus
from agentflow_core.audit.catalog_audit_service import record_catalog_mutation
from agentflow_core.catalog_authoring.catalog_draft_service import lock_catalog_draft, mark_catalog_draft_created
from agentflow_core.database.migration_models import ArtifactInstance
from agentflow_core.guardrails.authoring import GuardrailCreateRequest
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.knowledge.authoring import KnowledgeBaseCreateDefinition

ResourceDraftKind = Literal["agent", "guardrail", "knowledge_base"]


class ResourceDraftContent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    definition: dict[str, JsonValue]

    @field_validator("definition")
    @classmethod
    def require_identity(cls, value: dict[str, JsonValue]) -> dict[str, JsonValue]:
        name = value.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("A resource draft requires a nonempty name")
        if "description" in value and not isinstance(value["description"], str):
            raise ValueError("A resource draft description must be a string")
        return value


class ResourceDraftState(BaseModel):
    model_config = ConfigDict(extra="forbid")
    stream_status: ArtifactStreamStatus | None = None
    created: bool = False
    created_at: str | None = None
    agent_id: str | None = None
    guardrail_id: str | None = None
    knowledge_base_id: str | None = None
    job_id: str | None = None
    assigned: bool = False
    discarded: bool = False
    discarded_at: str | None = None

    @model_validator(mode="after")
    def exclusive_resolution(self) -> "ResourceDraftState":
        if self.created and self.discarded:
            raise ValueError("A created draft cannot be discarded.")
        return self


class GuardrailDraftContent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    definition: GuardrailCreateRequest


class KnowledgeBaseDraftContent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    definition: KnowledgeBaseCreateDefinition


class ResourceDraftAlreadyCreated(Exception):
    def __init__(self, resource_id: str, job_id: str | None):
        self.resource_id = resource_id
        self.job_id = job_id
        super().__init__("This draft was already created.")


@dataclass(frozen=True, slots=True)
class ResourceDraftCreation:
    draft_id: str
    kind: ResourceDraftKind
    content: dict[str, Any]
    principal: AuthenticatedPrincipal

    async def lock(self, session: AsyncSession) -> ArtifactInstance:
        draft = await lock_catalog_draft(session, self.draft_id, self.kind, self.content)
        state = cast(dict[str, Any], draft.state)
        if state.get("created"):
            raise ResourceDraftAlreadyCreated(state[f"{self.kind}_id"], state.get("job_id"))
        return draft

    async def finish(self, session: AsyncSession, resource_id: str, *, job_id: str | None = None) -> None:
        draft = await lock_catalog_draft(session, self.draft_id, self.kind, self.content)
        if self.kind != "agent":
            # Agent creation already records its complete definition in its owning service.
            await record_catalog_mutation(
                session,
                self.principal,
                action=f"{self.kind}.create",
                kind=self.kind,
                resource_id=resource_id,
                before=None,
                after=self.content["definition"],
                origin_draft=draft,
            )
        await mark_catalog_draft_created(session, draft, self.kind, resource_id, assigned=False, job_id=job_id)
