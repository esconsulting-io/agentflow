"""Durable catalog mutation evidence without copying source or private content."""

import hashlib
import json
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.agent_tool_requirements import ToolGrantChanges
from agentflow_core.audit.catalog_origin_service import record_catalog_origin
from agentflow_core.database.admin_audit_store import record_audit_event_in_session
from agentflow_core.database.migration_models import ArtifactInstance
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.skills.content_review import SkillReviewFlag
from agentflow_core.utils.json_types import JsonObject


def _snapshot(value: dict[str, Any] | None) -> dict[str, Any] | None:
    if value is None:
        return None
    return {
        **{
            key: value[key]
            for key in ("name", "available", "revision", "agent_ids", "block_ids", "mutated_block_ids")
            if key in value
        },
        "definition_sha256": hashlib.sha256(
            json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
        ).hexdigest(),
    }


async def record_catalog_mutation(
    session: AsyncSession,
    principal: AuthenticatedPrincipal,
    *,
    action: str,
    kind: str,
    resource_id: str,
    before: JsonObject | None,
    after: JsonObject | None,
    origin_draft: ArtifactInstance | None = None,
    skill_text_flags: list[SkillReviewFlag] | None = None,
    restored_from_revision: int | None = None,
) -> None:
    """Join the mutation transaction: audit failure rolls back the mutation."""
    before_snapshot = _snapshot(before)
    after_snapshot = _snapshot(after)
    if restored_from_revision is not None and after_snapshot is not None:
        after_snapshot["restored_from_revision"] = restored_from_revision
    if skill_text_flags and after_snapshot is not None:
        after_snapshot["changed_skill_text_flags"] = skill_text_flags
    if kind == "skill" and (changes := ToolGrantChanges.take(session)) is not None:
        if changes.removed:
            before_snapshot = {
                **(before_snapshot or {}),
                "revoked_tools": [
                    {"agent_id": agent_id, "tool_id": tool_id} for agent_id, tool_id in sorted(changes.removed)
                ],
            }
        if changes.added:
            after_snapshot = {
                **(after_snapshot or {}),
                "granted_tools": [
                    {"agent_id": agent_id, "tool_id": tool_id} for agent_id, tool_id in sorted(changes.added)
                ],
            }
    await record_audit_event_in_session(
        session,
        tenant_name=principal.tenant_name,
        actor_user_id=principal.user_id,
        actor_principal_kind=principal.principal_kind,
        action=action,
        resource_type=kind,
        resource_id=resource_id,
        before=before_snapshot,
        after=after_snapshot,
    )
    if action.endswith(".create"):
        if after_snapshot is None:
            raise ValueError("Catalog creation requires its definition snapshot")
        await record_catalog_origin(
            session,
            kind=kind,
            resource_id=resource_id,
            definition_sha256=after_snapshot["definition_sha256"],
            draft=origin_draft,
        )
