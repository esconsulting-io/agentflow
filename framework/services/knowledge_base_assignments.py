"""Helpers for validating and reconciling agent knowledge-base grants."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
import uuid

import sqlalchemy as sa

from framework.agents.configuration_errors import AgentConfigurationConflict
from framework.context.tool_context import get_auth_principal, get_knowledge_bases
from framework.database.migration_models import AgentKnowledgeBases, KnowledgeBaseModel
from framework.identity.authorization import principal_can_administer_agent_resources
from framework.identity.principal import AuthenticatedPrincipal


@dataclass(frozen=True, slots=True)
class KnowledgeBaseAssignmentAuthorization:
    """Scope decisions for one batched assignment projection."""

    readable_ids: frozenset[str]
    manageable_ids: frozenset[str]


KnowledgeBaseAssignmentAuthorizer = Callable[[list[str], Any | None], Awaitable[KnowledgeBaseAssignmentAuthorization]]


def knowledge_base_assignment_selection() -> list[str] | None:
    """Control-plane administrators manage assignments independently of their chat's retrieval selection."""
    selected = get_knowledge_bases()
    if selected is not None and principal_can_administer_agent_resources(get_auth_principal()):
        return None
    return selected


def runtime_visible_knowledge_base_ids(
    knowledge_base_ids: list[str],
    *,
    principal: AuthenticatedPrincipal | None = None,
) -> list[str]:
    """Project durable assignments through the signed runtime KB ceiling."""
    if principal is None:
        principal = get_auth_principal()
    from framework.execution.scoped_runtime import (  # noqa: PLC0415  # LAYER-1: cycle, framework.execution.scoped_runtime imports this module at load time
        runtime_resource_is_enabled,
    )

    return [
        kb_id
        for kb_id in knowledge_base_ids
        if runtime_resource_is_enabled(
            principal,
            resource_type="knowledge_base",
            resource_name=kb_id,
            resource_id=kb_id,
        )
    ]


def _canonical_knowledge_base_ids(knowledge_bases: list[Any]) -> list[str]:
    """Require unique canonical UUID strings, preserving request order."""
    validated: list[str] = []
    seen: set[str] = set()
    for raw_id in knowledge_bases:
        if not isinstance(raw_id, str):
            raise AgentConfigurationConflict("Knowledge base ids must be strings")
        try:
            parsed = uuid.UUID(raw_id)
        except ValueError as exc:
            raise AgentConfigurationConflict(f"Invalid knowledge base id: {raw_id}") from exc

        kb_id = str(parsed)
        if raw_id != kb_id:
            raise AgentConfigurationConflict(f"Knowledge base id must use canonical UUID form: {raw_id}")
        if kb_id in seen:
            raise AgentConfigurationConflict(f"Duplicate knowledge base id: {kb_id}")
        seen.add(kb_id)
        validated.append(kb_id)
    return validated


def _runtime_denied_ids(knowledge_base_ids: list[str], principal: AuthenticatedPrincipal | None) -> list[str]:
    visible = set(runtime_visible_knowledge_base_ids(knowledge_base_ids, principal=principal))
    return [kb_id for kb_id in knowledge_base_ids if kb_id not in visible]


async def _load_retained_ids(active_session: Any, agent_id: str | None, *, lock_for_assignment: bool) -> set[str]:
    if agent_id is None:
        return set()
    query = (
        sa.select(AgentKnowledgeBases.knowledge_base_id)
        .join(KnowledgeBaseModel, KnowledgeBaseModel.id == AgentKnowledgeBases.knowledge_base_id)
        .where(
            AgentKnowledgeBases.agent_id == agent_id,
            AgentKnowledgeBases.is_active.is_(True),
            KnowledgeBaseModel.is_active.is_(True),
        )
    )
    if lock_for_assignment:
        query = query.with_for_update(read=True)
    rows = await active_session.execute(query)
    return {str(kb_id) for kb_id in rows.scalars().all()}


async def _load_existing_ids(
    active_session: Any, agent_id: str | None, uuid_ids: list[uuid.UUID], *, lock_for_assignment: bool
) -> set[str]:
    """Active KBs among ``uuid_ids`` that are available or already registered to the agent."""
    availability = KnowledgeBaseModel.available.is_(True)
    if agent_id is not None:
        availability = sa.or_(
            availability,
            sa.exists(
                sa.select(1).where(
                    AgentKnowledgeBases.agent_id == agent_id,
                    AgentKnowledgeBases.knowledge_base_id == KnowledgeBaseModel.id,
                    AgentKnowledgeBases.is_active.is_(True),
                )
            ),
        )
    query = sa.select(KnowledgeBaseModel.id).where(
        KnowledgeBaseModel.id.in_(uuid_ids),
        KnowledgeBaseModel.is_active.is_(True),
        availability,
    )
    if lock_for_assignment:
        query = query.with_for_update(read=True)
    rows = await active_session.execute(query)
    return {str(kb_id) for kb_id in rows.scalars().all()}


async def _owner_scope_hidden_retained(
    active_session: Any,
    authorize_assignment: KnowledgeBaseAssignmentAuthorizer,
    *,
    validated: list[str],
    retained: set[str],
    retained_denied: set[str],
) -> set[str]:
    """Enforce owner-scope management rights; return retained ids the selected scope cannot even read."""
    candidates = list(dict.fromkeys([*validated, *sorted(retained)]))
    authorization = await authorize_assignment(candidates, active_session)
    denied_by_owner_scope = [
        kb_id
        for kb_id in validated
        if kb_id not in authorization.manageable_ids
        and (kb_id not in retained or kb_id not in authorization.readable_ids)
    ]
    if denied_by_owner_scope:
        raise AgentConfigurationConflict(
            "Knowledge base ids are unavailable in this selected scope: " + ", ".join(denied_by_owner_scope)
        )
    requested = set(validated)
    denied_visible_removals = [
        kb_id
        for kb_id in sorted(retained)
        if kb_id not in requested
        and kb_id not in retained_denied
        and kb_id in authorization.readable_ids
        and kb_id not in authorization.manageable_ids
    ]
    if denied_visible_removals:
        raise AgentConfigurationConflict(
            "Knowledge base assignments cannot be removed from an inherited scope: "
            + ", ".join(denied_visible_removals)
        )
    # Preserve only assignments the selected scope cannot even read.
    # They were omitted from the projected response and must not be
    # detached by a full-form edit that could not include them.
    return {kb_id for kb_id in retained if kb_id not in authorization.readable_ids}


def _require_execution_scope(
    validated: list[str], selected_kb_ids: list[str] | None, principal: AuthenticatedPrincipal | None
) -> None:
    denied_by_selected_scope = [
        kb_id for kb_id in validated if selected_kb_ids is not None and kb_id not in selected_kb_ids
    ]
    denied_by_runtime_scope = _runtime_denied_ids(validated, principal)
    denied_by_execution_scope = list(dict.fromkeys([*denied_by_selected_scope, *denied_by_runtime_scope]))
    if denied_by_execution_scope:
        raise AgentConfigurationConflict(
            "Knowledge base ids are unavailable in this execution scope: " + ", ".join(denied_by_execution_scope)
        )


async def _validate_in_session(
    active_session: Any,
    validated: list[str],
    *,
    agent_id: str | None,
    lock_for_assignment: bool,
    authorize_assignment: KnowledgeBaseAssignmentAuthorizer | None,
    principal: AuthenticatedPrincipal | None,
    selected_kb_ids: list[str] | None,
) -> tuple[set[str], list[str]]:
    """Return the existing ids and the retained ids implicitly kept beyond ``validated``."""
    retained = await _load_retained_ids(active_session, agent_id, lock_for_assignment=lock_for_assignment)
    retained_ids = list(retained)
    retained_denied = set(_runtime_denied_ids(retained_ids, principal))
    if selected_kb_ids is not None:
        retained_denied.update(kb_id for kb_id in retained if kb_id not in selected_kb_ids)
    if authorize_assignment is not None:
        retained_denied.update(
            await _owner_scope_hidden_retained(
                active_session,
                authorize_assignment,
                validated=validated,
                retained=retained,
                retained_denied=retained_denied,
            )
        )
    _require_execution_scope(validated, selected_kb_ids, principal)
    requested = set(validated)
    implicitly_retained = [kb_id for kb_id in sorted(retained_denied) if kb_id not in requested]
    uuid_ids = [uuid.UUID(kb_id) for kb_id in (*validated, *implicitly_retained)]
    existing = await _load_existing_ids(active_session, agent_id, uuid_ids, lock_for_assignment=lock_for_assignment)
    return existing, implicitly_retained


async def validate_knowledge_base_ids(
    db: Any,
    knowledge_bases: list[str] | None,
    *,
    agent_id: str | None = None,
    session: Any | None = None,
    lock_for_assignment: bool = False,
    authorize_assignment: KnowledgeBaseAssignmentAuthorizer | None = None,
) -> list[str]:
    """Validate available KBs while retaining existing disabled registrations."""
    if knowledge_bases is None:
        return []
    if not isinstance(knowledge_bases, list):
        raise AgentConfigurationConflict("Knowledge base ids must be a list")
    if not knowledge_bases and agent_id is None:
        return []

    validated = _canonical_knowledge_base_ids(knowledge_bases)

    # Runtime-auth scope is an execution ceiling for new assignments. Existing
    # active registrations may remain attached while scoped off so an unrelated
    # agent edit does not silently remove durable configuration; execution paths
    # still filter those registrations through the signed runtime policy.
    principal = get_auth_principal()
    selected_kb_ids = knowledge_base_assignment_selection()

    async def validate_in_session(active_session: Any) -> tuple[set[str], list[str]]:
        return await _validate_in_session(
            active_session,
            validated,
            agent_id=agent_id,
            lock_for_assignment=lock_for_assignment,
            authorize_assignment=authorize_assignment,
            principal=principal,
            selected_kb_ids=selected_kb_ids,
        )

    if session is None:
        async with db.async_session_factory() as owned_session:
            existing, implicit = await validate_in_session(owned_session)
    else:
        existing, implicit = await validate_in_session(session)
    validated = [*validated, *implicit]
    implicitly_retained = set(implicit)

    missing = [kb_id for kb_id in validated if kb_id not in existing]
    stale_hidden = implicitly_retained.intersection(missing)
    if stale_hidden:
        # A KB can retire between the retained-assignment projection and the
        # existence check when the compatibility preflight is not locked.
        # Drop that stale implicit retention without disclosing its ID.
        validated = [kb_id for kb_id in validated if kb_id not in stale_hidden]
        missing = [kb_id for kb_id in missing if kb_id not in stale_hidden]
    if missing:
        raise AgentConfigurationConflict(
            f"Knowledge base ids not found, inactive, or unavailable: {', '.join(missing)}"
        )

    return validated
