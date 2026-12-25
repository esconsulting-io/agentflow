"""Transactional finalization of reviewed tool and skill drafts."""

from typing import Any, Literal, cast
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.agent_tool_requirements import ToolGrantChanges
from agentflow_core.artifacts.artifact_review_markers import review_marker_id
from agentflow_core.audit.catalog_audit_service import record_catalog_mutation
from agentflow_core.catalog.agent_catalog_access import require_configurable_agents
from agentflow_core.catalog_authoring.resource_assignments import ResourceAssignments
from agentflow_core.conversations.access_control_service import require_conversation_access
from agentflow_core.database.agent_assignment_store import lock_active_agents_in_session
from agentflow_core.database.artifact_read_store import ArtifactReadStore
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import (
    ArtifactInstance,
    Conversation,
    ConversationMarker,
    SkillModel,
    ToolModel,
)
from agentflow_core.domain_errors import CatalogDraftError
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.db_session import write_scope
from agentflow_core.utils.json_types import JsonObject


class CatalogDraftAlreadyFinalized(Exception):  # noqa: N818 - a control-flow signal, not an error
    """A concurrent retry finalized the draft while this request waited on its lock.

    Raised inside the finalizing session so the session closes before the caller reads the saved resource: the
    read opens its own tenant session, and opening it while the lock session is still held nests (QRY-2).
    """

    def __init__(self, resource_id: str) -> None:
        super().__init__(resource_id)
        self.resource_id = resource_id


CatalogDraftKind = Literal["tool", "skill", "agent", "guardrail", "knowledge_base"]


async def require_catalog_draft(draft_id: str, kind: CatalogDraftKind, user_id: str) -> Any:
    draft = await ArtifactReadStore(await get_database()).get_artifact(draft_id)
    if draft is None or cast(str, draft.artifact_type) != f"draft_{kind}" or draft.draft is not None:
        raise CatalogDraftError("The catalog draft does not exist.")
    await require_conversation_access(draft.conversation_id, user_id, required_access_level="editor")
    return draft


async def lock_catalog_draft(
    session: AsyncSession, draft_id: str, kind: CatalogDraftKind, content: JsonObject
) -> ArtifactInstance:
    draft = await session.scalar(select(ArtifactInstance).where(ArtifactInstance.id == draft_id).with_for_update())
    if draft is None or cast(str, draft.artifact_type) != f"draft_{kind}" or draft.draft_owner_call_id is not None:
        raise CatalogDraftError("The catalog draft does not exist.")
    state = cast(dict[str, Any], draft.state)
    if state.get("discarded"):
        raise CatalogDraftError("A discarded draft cannot be saved.")
    if not state.get("created") and cast(dict[str, Any], draft.content) != content:
        raise CatalogDraftError("The draft changed during review. Reload it and review again.")
    return draft


async def mark_catalog_draft_created(
    session: AsyncSession,
    draft: ArtifactInstance,
    kind: CatalogDraftKind,
    resource_id: str,
    *,
    assigned: bool,
    job_id: str | None = None,
) -> None:
    now = utc_now_aware()
    state = cast(dict[str, Any], draft.state)
    if job_id is not None:
        state = {**state, "job_id": job_id}
    draft.state = {
        **state,
        "created": True,
        "created_at": state.get("created_at") if state.get("created") else now.isoformat(),
        f"{kind}_id": resource_id,
        "assigned": assigned,
    }
    draft.updated_at = now
    await session.execute(
        update(Conversation)
        .where(Conversation.id == draft.conversation_id)
        .values(updated_at=utc_now_aware(), replay_version=Conversation.replay_version + 1)
    )
    await session.execute(
        update(ConversationMarker)
        .where(ConversationMarker.id == review_marker_id(cast(str, draft.conversation_id), cast(str, draft.id)))
        .values(state="resolved", resolved_at=utc_now_aware(), updated_at=utc_now_aware())
    )


async def assign_saved_catalog_draft(
    draft_id: str,
    kind: Literal["tool", "skill"],
    content: JsonObject,
    agent_ids: list[str],
    principal: AuthenticatedPrincipal,
    *,
    session: AsyncSession | None = None,
) -> str | None:
    """Idempotent retry and assignment repair for an already finalized draft."""
    db = await get_database()
    async with write_scope(db, session) as write_session:
        draft = await lock_catalog_draft(write_session, draft_id, kind, content)
        if not draft.state.get("created"):
            return None
        resource_id = draft.state.get(f"{kind}_id")
        if not isinstance(resource_id, str):
            raise CatalogDraftError("The saved draft is missing its catalog identifier.")
        model = ToolModel if kind == "tool" else SkillModel
        try:
            resource_uuid = UUID(resource_id)
        except ValueError as exc:
            raise CatalogDraftError("The saved draft has an invalid catalog identifier.") from exc
        await require_configurable_agents(write_session, principal, agent_ids)
        resource = await write_session.get(model, resource_uuid)
        if resource is None or resource.archived_at is not None:
            raise CatalogDraftError("The saved draft's catalog resource no longer exists.")
        if kind == "tool":
            await lock_active_agents_in_session(write_session, agent_ids)
            await ResourceAssignments(db).assign_tool_to_agents(agent_ids, resource_id, session=write_session)
        else:
            ToolGrantChanges.track(write_session)
            await ResourceAssignments(db).assign_skill_to_agents(agent_ids, resource_id, session=write_session)
        if agent_ids:
            await record_catalog_mutation(
                write_session,
                principal,
                action=f"{kind}.assign",
                kind=kind,
                resource_id=resource_id,
                before=None,
                after={"agent_ids": agent_ids},
            )
        if agent_ids and not draft.state.get("assigned"):
            await mark_catalog_draft_created(write_session, draft, kind, resource_id, assigned=True)
        return resource_id
