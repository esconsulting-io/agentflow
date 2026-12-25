"""Agent definitions, catalog assignments and resource requirements in the tenant transaction."""

from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any, cast

from sqlalchemy import desc, func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.agent_tool_requirements import (
    sync_agent_tool_requirements,
)
from agentflow_core.catalog.agent_definition_store import (
    lock_agent_model_policy_in_session,
    require_agent_name_available,
)
from agentflow_core.catalog.agent_mapping import agent_model_to_config
from agentflow_core.catalog.agent_resource_tool_requirements import (
    AgentResourceType,
    InvalidToolAssignmentsError,
    lock_catalog_resource_assignments,
)
from agentflow_core.catalog.assignment import (
    AssignmentSource,
    ToolAssignmentSource,
)
from agentflow_core.catalog_authoring.resource_assignments import ResourceAssignments
from agentflow_core.database import row_mapping
from agentflow_core.database._postgresql_helpers import _validate_agent_name
from agentflow_core.database.agent_assignment_store import (
    _assignment_identifiers,
)
from agentflow_core.database.agent_definition_history import (
    AgentDefinitionRevisionConflict,
    agent_definition_document,
    retain_agent_definition_change,
)
from agentflow_core.database.catalog_locks import acquire_locks, agent_lock_key
from agentflow_core.database.migration_models import Agent
from agentflow_core.knowledge.knowledge_base_assignments import (
    KnowledgeBaseAssignmentAuthorizer,
    validate_knowledge_base_ids,
)
from agentflow_core.llm.llm_config import (
    TENANT_OWNED_SYSTEM_AGENT_LLM_CONFIG_KEYS,
    apply_llm_config_update,
)
from agentflow_core.llm.tenant_resolver import tenant_model_resolver
from agentflow_core.models.agent_models import (
    SYSTEM_AGENT_OVERRIDDEN_FIELDS,
    AgentConfig,
)
from agentflow_core.scoping.resource_binding_writes import delete_agent_bindings_in_session
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.db_session import session_scope, write_scope


@dataclass(frozen=True, slots=True)
class AgentCatalogStore(ResourceAssignments):
    @staticmethod
    async def _validate_agent_model_change_in_session(
        session: AsyncSession, current: Agent | None, llm_config: dict[str, Any], is_active: bool
    ) -> None:
        model = llm_config.get("model")
        if is_active and (current is None or not current.is_live or model != current.llm_config.get("model")):
            await tenant_model_resolver().validate_agent_model_selection_in_session(session, model)

    async def apply_resource_assignment_exclusions(
        self,
        *,
        skill_assignments: list[tuple[str, str]],
        artifact_assignments: list[tuple[str, str]],
        session: AsyncSession | None = None,
    ) -> None:
        """Apply installation exclusions to system agents in at most two statements."""
        if not skill_assignments and not artifact_assignments:
            return
        async with write_scope(self.db, session) as session:
            for table, column, assignments in (
                ("agent_skills", "skill_id", skill_assignments),
                ("agent_artifacts", "artifact_id", artifact_assignments),
            ):
                if assignments:
                    await session.execute(
                        text(
                            f"UPDATE {table} AS assignment SET archived_at = CURRENT_TIMESTAMP "  # noqa: S608  # QRY-5[fixed-identifier]: table/column come from the literal tuples of this loop
                            "FROM agents AS agent, jsonb_to_recordset(CAST(:bindings AS jsonb)) "
                            "AS binding(agent_name text, resource_id text) "
                            "WHERE assignment.agent_id = agent.id AND agent.name = binding.agent_name "
                            f"AND assignment.{column} = CAST(binding.resource_id AS uuid) "
                            "AND agent.is_system_agent = true AND assignment.archived_at IS NULL"
                        ),
                        {
                            "bindings": json.dumps(
                                [{"agent_name": name, "resource_id": rid} for name, rid in assignments]
                            )
                        },
                    )

    async def create_agent_in_session(self, session: AsyncSession, agent: AgentConfig) -> Agent:
        agent_name = _validate_agent_name(agent.name)
        await require_agent_name_available(session, name=agent_name)
        await lock_agent_model_policy_in_session(session)
        await acquire_locks(session, [agent_lock_key(str(agent.id))])
        await self._validate_agent_model_change_in_session(session, None, agent.llm_config, agent.is_active)
        db_agent = Agent(
            id=agent.id,
            name=agent_name,
            description=agent.description,
            icon=agent.icon,
            created_by_user_id=getattr(agent, "created_by_user_id", None),  # Auth0 user ID string
            is_system_agent=agent.is_system_agent,
            sub_agent_count=agent.sub_agent_count,
            llm_config=agent.llm_config,
            memory_policy=agent.memory_policy.model_dump(),
            additional_context=agent.additional_context,
            max_turns=agent.max_turns,
            voice=agent.voice,
            style=agent.style,
            verbosity=agent.verbosity,
            prompt_chips=[chip.model_dump() for chip in agent.prompt_chips] if agent.prompt_chips is not None else None,
            kb_retrieval_options=agent.kb_retrieval_options.model_dump(),
            keep_messages=agent.keep_messages,
            extra_metadata={
                **(agent.metadata or {}),
                **({"label": agent.label} if agent.label is not None else {}),
                **({"icon_color": agent.icon_color} if agent.icon_color is not None else {}),
            },
            created_at=agent.created_at,
            updated_at=agent.updated_at,
            archived_at=None if agent.is_active else utc_now_aware(),
            available=agent.available,
        )
        session.add(db_agent)
        return db_agent

    async def create_agent(self, agent: AgentConfig, *, session: AsyncSession | None = None) -> AgentConfig:
        """Create a new agent."""
        try:
            async with write_scope(self.db, session) as session:
                db_agent = await self.create_agent_in_session(session, agent)
                await session.flush()  # load server defaults (revision, timestamps) before the scope commits
                return agent_model_to_config(db_agent)

        except SQLAlchemyError as e:
            e.add_note(f"Failed to create agent {agent.id}")
            raise

    async def _update_agent_in_session(
        self,
        session: AsyncSession,
        agent_id: str,
        updates: dict[str, Any],
        *,
        metadata_patch: dict[str, object] | None = None,
        admin_settings_update: bool = False,
        expected_revision: int | None = None,
        actor_user_id: str | None = None,
    ) -> Agent | None:
        if "revision" in updates:
            raise ValueError("Agent definition revision is server-managed")
        if "llm_config" in updates or updates.get("is_active") is True:
            await lock_agent_model_policy_in_session(session)
        await acquire_locks(session, [agent_lock_key(agent_id)])
        db_agent = await session.get(Agent, agent_id, with_for_update=True, populate_existing=True)
        if not db_agent:
            return None
        current_revision = cast(int, db_agent.revision)
        if expected_revision is not None and current_revision != expected_revision:
            raise AgentDefinitionRevisionConflict(current_revision)
        before_definition = agent_definition_document(db_agent)
        if "name" in updates:
            agent_name = _validate_agent_name(updates["name"])
            updates["name"] = agent_name
            if agent_name.lower() != (db_agent.name or "").lower():
                await require_agent_name_available(session, name=agent_name, exclude_agent_id=agent_id)
        overridden_fields = updates.keys() | (metadata_patch or {}).keys()
        if admin_settings_update and "llm_config" in updates:
            current_config = db_agent.llm_config
            config = apply_llm_config_update(current_config, updates["llm_config"])
            model_settings_changed = any(
                current_config.get(key) != config.get(key)
                for key in (current_config.keys() | config.keys()) - TENANT_OWNED_SYSTEM_AGENT_LLM_CONFIG_KEYS
            )
            if not model_settings_changed:
                overridden_fields.discard("llm_config")
            updates = {**updates, "llm_config": config}
        await self._validate_agent_model_change_in_session(
            session,
            db_agent,
            updates.get("llm_config", db_agent.llm_config),
            updates.get("is_active", db_agent.is_live),
        )
        remember_overrides = admin_settings_update and cast(bool, db_agent.is_system_agent)
        if metadata_patch or remember_overrides:
            saved_metadata = cast(dict[str, Any] | None, db_agent.extra_metadata)
            metadata = {**(saved_metadata or {}), **(metadata_patch or {})}
            clear_label = metadata_patch is not None and "label" in metadata_patch and metadata["label"] is None
            if remember_overrides:
                overrides = set(metadata.get(SYSTEM_AGENT_OVERRIDDEN_FIELDS, ())) | overridden_fields
                if clear_label:
                    overrides.discard("label")
                metadata[SYSTEM_AGENT_OVERRIDDEN_FIELDS] = sorted(overrides)
            if clear_label:
                del metadata["label"]
            updates = {**updates, "metadata": metadata}
        updates = dict(updates)
        if "is_active" in updates:
            db_agent.set_live(bool(updates.pop("is_active")))
        row_mapping.apply_updates(db_agent, updates)
        retain_agent_definition_change(session, db_agent, before_definition, actor_user_id)
        db_agent.updated_at = utc_now_aware()
        return db_agent

    async def update_agent(
        self, agent_id: str, updates: dict[str, object], *, session: AsyncSession | None = None
    ) -> AgentConfig | None:
        """Update an agent."""
        try:
            async with write_scope(self.db, session) as session:
                db_agent = await self._update_agent_in_session(session, agent_id, updates)
                if db_agent is None:
                    return None
                await session.flush()  # load server defaults (revision, timestamps) before the scope commits
                return agent_model_to_config(db_agent)

        except SQLAlchemyError as e:
            e.add_note(f"Failed to update agent {agent_id}")
            raise

    async def _replace_agent_resource_assignments_in_session(
        self,
        session: AsyncSession,
        agent_id: str,
        table: str,
        resource_column: str,
        resource_ids: list[str],
        *,
        assignment_source: ToolAssignmentSource | None = None,
    ) -> None:
        table, resource_column = _assignment_identifiers(table, resource_column)
        selected = f"({resource_column} = ANY(CAST(:resource_ids AS uuid[])))"
        await session.execute(
            text(
                f"UPDATE {table} SET archived_at = CASE WHEN {selected} THEN NULL "  # noqa: S608  # QRY-5[fixed-identifier]: table/column checked by _assignment_identifiers
                "ELSE COALESCE(archived_at, CURRENT_TIMESTAMP) END, "
                "updated_at = CURRENT_TIMESTAMP WHERE agent_id = :agent_id "
                f"AND (archived_at IS NULL) IS DISTINCT FROM {selected}"
            ),
            {"agent_id": agent_id, "resource_ids": resource_ids},
        )
        source_column = ", assignment_source" if assignment_source is not None else ""
        source_value = ", :assignment_source" if assignment_source is not None else ""
        # An explicitly submitted selection is user-owned even if its value is unchanged.
        # Managed reconciliation cannot demote a retained user decision.
        source_update = (
            f", assignment_source = CASE WHEN {table}.assignment_source = 'user' THEN 'user' "
            "ELSE EXCLUDED.assignment_source END"
            if assignment_source is not None
            else ""
        )
        source_changed = (
            f" OR ({table}.assignment_source = 'system_default' AND EXCLUDED.assignment_source = 'user')"
            if assignment_source is not None
            else ""
        )
        await session.execute(
            text(
                f"INSERT INTO {table} (agent_id, {resource_column}{source_column}) "  # noqa: S608  # QRY-5[fixed-identifier]: table/column checked by _assignment_identifiers
                f"SELECT :agent_id, desired.resource_id{source_value} "
                f"FROM unnest(CAST(:resource_ids AS uuid[])) AS desired(resource_id) "
                f"ON CONFLICT (agent_id, {resource_column}) DO UPDATE SET "
                f"archived_at = NULL{source_update}, updated_at = CURRENT_TIMESTAMP "
                f"WHERE {table}.archived_at IS NOT NULL{source_changed}"
            ),
            {
                "agent_id": agent_id,
                "resource_ids": resource_ids,
                **({"assignment_source": assignment_source} if assignment_source is not None else {}),
            },
        )

    async def _replace_agent_artifact_assignments_in_session(
        self,
        session: AsyncSession,
        agent_id: str,
        artifact_ids: list[str],
        *,
        assignment_source: ToolAssignmentSource = AssignmentSource.USER.value,
    ) -> None:
        await self._replace_agent_resource_assignments_in_session(
            session, agent_id, "agent_artifacts", "artifact_id", artifact_ids, assignment_source=assignment_source
        )

    async def replace_agent_assignments_in_session(
        self,
        session: AsyncSession,
        agent_id: str,
        *,
        tool_ids: list[str] | None = None,
        kb_ids: list[str] | None = None,
        skill_ids: list[str] | None = None,
        artifact_ids: list[str] | None = None,
        artifact_assignment_source: ToolAssignmentSource = AssignmentSource.USER.value,
        tool_approval_overrides: dict[str, bool] | None = None,
    ) -> None:
        await lock_catalog_resource_assignments(
            session, knowledge_base_ids=kb_ids, skill_ids=skill_ids, artifact_ids=artifact_ids, tool_ids=tool_ids
        )
        await acquire_locks(session, [agent_lock_key(agent_id)])
        resources = (
            ("agent_knowledge_bases", "knowledge_base_id", kb_ids),
            ("agent_skills", "skill_id", skill_ids),
        )
        for table, column, resource_ids in resources:
            if resource_ids is not None:
                await self._replace_agent_resource_assignments_in_session(
                    session,
                    agent_id,
                    table,
                    column,
                    resource_ids,
                    assignment_source=AssignmentSource.USER.value if table == "agent_skills" else None,
                )
        if artifact_ids is not None:
            await self._replace_agent_artifact_assignments_in_session(
                session,
                agent_id,
                artifact_ids,
                assignment_source=artifact_assignment_source,
            )
        if tool_ids is not None:
            await self._replace_agent_tool_assignments_in_session(
                session,
                agent_id,
                tool_ids,
            )
        else:
            await sync_agent_tool_requirements(self.db, agent_ids=[agent_id], session=session)
        if tool_approval_overrides:
            if any(type(value) is not bool for value in tool_approval_overrides.values()):
                raise ValueError("Tool approval overrides must contain exact booleans")
            result = await session.execute(
                text("""
                    UPDATE agent_tools AS assignment
                    SET config = jsonb_set(
                            COALESCE(assignment.config, '{}'::jsonb), '{require_approval}', incoming.value),
                        updated_at = CURRENT_TIMESTAMP
                    FROM jsonb_each(CAST(:overrides AS jsonb)) AS incoming
                    WHERE assignment.agent_id = :agent_id
                      AND assignment.tool_id = CAST(incoming.key AS uuid)
                      AND assignment.archived_at IS NULL
                    RETURNING assignment.tool_id::text
                """),
                {"agent_id": agent_id, "overrides": json.dumps(tool_approval_overrides)},
            )
            missing = sorted(set(tool_approval_overrides) - set(result.scalars().all()))
            if missing:
                raise InvalidToolAssignmentsError(
                    f"Active tool assignment '{missing[0]}' not found for agent '{agent_id}'"
                )

    async def update_agent_configuration_in_session(
        self,
        session: AsyncSession,
        agent_id: str,
        updates: dict[str, object],
        *,
        tool_ids: list[str] | None = None,
        kb_ids: list[str] | None = None,
        skill_ids: list[str] | None = None,
        artifact_ids: list[str] | None = None,
        tool_approval_overrides: dict[str, bool] | None = None,
        metadata_patch: dict[str, object] | None = None,
        admin_settings_update: bool = False,
        expected_revision: int | None = None,
        actor_user_id: str | None = None,
    ) -> AgentConfig | None:
        await lock_catalog_resource_assignments(
            session, knowledge_base_ids=kb_ids, skill_ids=skill_ids, artifact_ids=artifact_ids, tool_ids=tool_ids
        )
        db_agent = (
            await self._update_agent_in_session(
                session,
                agent_id,
                updates,
                metadata_patch=metadata_patch,
                admin_settings_update=admin_settings_update,
                expected_revision=expected_revision,
                actor_user_id=actor_user_id,
            )
            if updates or metadata_patch
            else await session.get(Agent, agent_id)
        )
        if db_agent is None:
            return None
        await self.replace_agent_assignments_in_session(
            session,
            agent_id,
            tool_ids=tool_ids,
            kb_ids=kb_ids,
            skill_ids=skill_ids,
            artifact_ids=artifact_ids,
            tool_approval_overrides=tool_approval_overrides,
        )
        return agent_model_to_config(db_agent)

    async def list_agent_identities(self, *, session: AsyncSession | None = None) -> list[tuple[str, str]]:
        """Read active names and IDs without hydrating executable agent configuration."""
        async with session_scope(self.db, session) as scoped:
            rows = await scoped.execute(
                select(Agent.id, Agent.name).where(Agent.live()).order_by(desc(Agent.updated_at))
            )
            return [(row.id, row.name) for row in rows]

    async def list_agents(
        self, limit: int | None = 50, active_only: bool = True, *, session: AsyncSession | None = None
    ) -> list[AgentConfig]:
        """List the most recently updated agents, up to ``limit``."""
        try:
            async with session_scope(self.db, session) as scoped_session:
                stmt = select(Agent)

                if active_only:
                    stmt = stmt.where(Agent.live())

                stmt = stmt.order_by(desc(Agent.updated_at))
                if limit is not None:
                    stmt = stmt.limit(limit)
                result = await scoped_session.execute(stmt)
                agents = result.scalars().all()

                return [agent_model_to_config(agent) for agent in agents]

        except SQLAlchemyError as e:
            e.add_note("Failed to list agents")
            raise

    async def delete_agent(self, agent_id: str, *, session: AsyncSession | None = None) -> bool:
        """Delete an agent."""
        try:
            async with write_scope(self.db, session) as session:
                await acquire_locks(session, [agent_lock_key(agent_id)])
                row = await session.get(Agent, agent_id)
                if not row:
                    return False
                parents = list(
                    (
                        await session.execute(
                            text("SELECT parent_id FROM agent_subagents WHERE child_id = :agent_id"),
                            {"agent_id": agent_id},
                        )
                    ).scalars()
                )
                await acquire_locks(session, [agent_lock_key(parent_id) for parent_id in parents])
                await session.delete(row)
                await session.flush()
                await delete_agent_bindings_in_session(session, agent_id)
                await sync_agent_tool_requirements(self.db, agent_ids=parents, session=session)
                return True
        except SQLAlchemyError as e:
            e.add_note(f"Failed to delete agent {agent_id}")
            raise

    async def count_agents(self, *, session: AsyncSession | None = None) -> int:
        """Return the total number of agents."""
        try:
            async with session_scope(self.db, session) as scoped:
                result = await scoped.execute(select(func.count(Agent.id)))
                return result.scalar_one()
        except SQLAlchemyError as e:
            e.add_note("Failed to count agents")
            raise


async def attach_agent_resource_with_required_tools(
    db: Any,
    agent_id: str,
    *,
    resource_type: AgentResourceType,
    resource_id: str,
    authorize_kb_assignment: KnowledgeBaseAssignmentAuthorizer | None = None,
    session: AsyncSession | None = None,
) -> None:
    """Atomically attach one resource root and converge the tools its graph requires.

    Derived skills and artifacts are composed at runtime, never persisted here.
    """
    owns_session = session is None
    async with session_scope(db, session) as session:
        await lock_catalog_resource_assignments(
            session,
            knowledge_base_ids=[resource_id] if resource_type == "knowledge_base" else None,
            skill_ids=[resource_id] if resource_type == "skill" else None,
            artifact_ids=[resource_id] if resource_type == "artifact" else None,
        )
        await acquire_locks(session, [agent_lock_key(agent_id)])
        if resource_type == "skill":
            await AgentCatalogStore(db).assign_skill(agent_id, resource_id, session=session)
        elif resource_type == "artifact":
            await AgentCatalogStore(db).assign_artifact(agent_id, resource_id, session=session)
        else:
            try:
                await validate_knowledge_base_ids(
                    db,
                    [resource_id],
                    agent_id=agent_id,
                    session=session,
                    lock_for_assignment=True,
                    authorize_assignment=authorize_kb_assignment,
                )
            except ValueError as exc:
                # The validator also inspects retained assignments that were not
                # submitted by this caller. Never echo those identifiers through
                # the catalog attach endpoint.
                raise ValueError("Knowledge base assignment could not be updated.") from exc
            await AgentCatalogStore(db).assign_knowledge_base(agent_id, resource_id, session=session)
        if owns_session:
            await session.commit()
