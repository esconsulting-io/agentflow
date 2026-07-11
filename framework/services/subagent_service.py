"""
Sub-agent service for managing dynamic user-created sub-agents.
"""

from typing import Any
import uuid

import sqlalchemy as sa
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import DEFAULT_MAX_REFLECTION_ATTEMPTS, DEFAULT_TOOL_LLM_CONFIG
from framework.database.agent_mapping import agent_model_to_config
from framework.database.connection import get_database
from framework.database.migration_models import (
    Agent as AgentModel,
    AgentSubagents,
    ArtifactModel,
    SkillModel,
    ToolModel,
)
from framework.llm.model_registry import normalize_llm_config
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import AgentConfig
from framework.personalization import DEFAULT_SUB_AGENT_VERBOSITY
from framework.services.knowledge_base_assignments import (
    reconcile_agent_knowledge_bases,
    validate_knowledge_base_ids,
)
from framework.utils.datetime_utils import utc_now_naive

logger = get_logger()


class InvalidToolAssignmentsError(ValueError):
    """Raised when tool assignments are malformed, duplicated, or outside the active catalog."""


async def _validate_catalog_resource_ids(db: Any, raw_ids: list[str] | None, model: Any, label: str) -> list[str]:
    """Validate and dedupe active catalog UUIDs before assignment."""
    if not raw_ids:
        return []

    validated_ids: list[str] = []
    seen: set[str] = set()
    uuid_ids: list[uuid.UUID] = []
    for raw_id in raw_ids:
        try:
            parsed = uuid.UUID(str(raw_id))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid {label} id: {raw_id}") from exc

        resource_id = str(parsed)
        if resource_id in seen:
            continue
        seen.add(resource_id)
        validated_ids.append(resource_id)
        uuid_ids.append(parsed)

    async with db.async_session_factory() as session:
        rows = await session.execute(
            sa.select(model.id).where(
                model.id.in_(uuid_ids),
                model.is_active.is_(True),
                model.enabled.is_(True),
            )
        )
        existing = {str(resource_id) for resource_id in rows.scalars().all()}

    missing = [resource_id for resource_id in validated_ids if resource_id not in existing]
    if missing:
        raise ValueError(f"{label.capitalize()} ids not found or inactive: {', '.join(missing)}")

    return validated_ids


async def validate_skill_ids(db: Any, skill_ids: list[str] | None) -> list[str]:
    return await _validate_catalog_resource_ids(db, skill_ids, SkillModel, "skill")


async def validate_artifact_ids(db: Any, artifact_ids: list[str] | None) -> list[str]:
    return await _validate_catalog_resource_ids(db, artifact_ids, ArtifactModel, "artifact")


async def validate_tool_names(db: Any, tool_names: list[str] | None) -> list[str]:
    """Validate exact, unique, active catalog tool names before assignment."""
    names = list(tool_names or [])
    if not names:
        return []

    seen: set[str] = set()
    for index, name in enumerate(names):
        if not isinstance(name, str) or not name or not name.strip():
            raise InvalidToolAssignmentsError(f"tool_assignments[{index}] must be a non-empty string")
        if name != name.strip():
            raise InvalidToolAssignmentsError(
                f"tool_assignments[{index}] must match the catalog name exactly without surrounding whitespace"
            )
        if name in seen:
            raise InvalidToolAssignmentsError(f"Duplicate tool assignment name at index {index}: {name!r}")
        seen.add(name)

    async with db.async_session_factory() as session:
        rows = await session.execute(select(ToolModel.name).where(ToolModel.name.in_(names), ToolModel.is_active))
        existing = set(rows.scalars().all())

    missing = [name for name in names if name not in existing]
    if missing:
        raise InvalidToolAssignmentsError(f"Tools not found or inactive: {', '.join(missing)}")
    return names


async def reconcile_agent_skills(db: Any, agent_id: str, skill_ids: list[str]) -> None:
    desired = set(skill_ids)
    current = set(await db.get_skills(agent_id))

    for skill_id in current - desired:
        await db.unassign_skill(agent_id, skill_id)
    for skill_id in desired - current:
        await db.assign_skill(agent_id, skill_id)


async def reconcile_agent_artifacts(db: Any, agent_id: str, artifact_ids: list[str]) -> None:
    desired = set(artifact_ids)
    current = set(await db.get_artifacts(agent_id))

    for artifact_id in current - desired:
        await db.unassign_artifact(agent_id, artifact_id)
    for artifact_id in desired - current:
        await db.assign_artifact(agent_id, artifact_id)


class SubAgentService:
    """Service for managing sub-agents."""

    @staticmethod
    async def create_sub_agent(
        parent_agent_id: str,
        user_id: str,
        name: str,
        description: str,
        label: str | None = None,
        system_prompt: str | None = None,
        llm_config: dict[str, Any] | None = None,
        icon: str | None = None,
        icon_type: str | None = None,
        icon_color: str | None = None,
        animation_type: str | None = None,
        enable_reflection: bool = False,
        require_approval: bool = False,
        voice: str = "default",
        style: str = "default",
        verbosity: str = DEFAULT_SUB_AGENT_VERBOSITY,
        custom_instructions: str | None = None,
        tool_assignments: list[str] | None = None,
        knowledge_bases: list[str] | None = None,
        skill_ids: list[str] | None = None,
        artifact_ids: list[str] | None = None,
    ) -> AgentConfig:
        """Create a new user sub-agent (dynamic, stored in tenant's database)."""
        db = await get_database()
        parent_agent = await db.get_agent(parent_agent_id)
        if not parent_agent:
            raise LookupError(f"Parent agent '{parent_agent_id}' not found")

        normalized_name = (name or "").strip()
        if not normalized_name:
            raise ValueError("Sub-agent name is required")
        if not isinstance(require_approval, bool):
            raise ValueError("require_approval must be a boolean")

        agent_id = str(uuid.uuid4())
        _created_at = utc_now_naive()
        agent_label = label if label else None
        selected_tool_names = await validate_tool_names(db, tool_assignments)
        validated_kb_ids = await validate_knowledge_base_ids(db, knowledge_bases)
        validated_skill_ids = await validate_skill_ids(db, skill_ids)
        validated_artifact_ids = await validate_artifact_ids(db, artifact_ids)

        metadata = {
            "tool_assignments": selected_tool_names,
            "skill_ids": validated_skill_ids,
            "artifact_ids": validated_artifact_ids,
            "require_approval": require_approval,
            "ui_created": True,
            "created_via": "api",
            "parent_agent_id": parent_agent_id,
        }
        if agent_label is not None:
            metadata["label"] = agent_label
        if icon_color is not None:
            metadata["icon_color"] = icon_color
        if animation_type is not None:
            metadata["animation_type"] = animation_type
        agent_config = AgentConfig(
            id=agent_id,
            name=normalized_name,
            label=agent_label,
            description=description,
            icon=icon or "users",
            icon_type=icon_type or "heroicon",
            icon_color=icon_color,
            created_by_user_id=user_id,
            is_system_agent=False,
            tool_count=len(selected_tool_names),
            sub_agent_count=0,
            llm_config=normalize_llm_config(llm_config or {}, defaults=DEFAULT_TOOL_LLM_CONFIG),
            system_prompt=system_prompt,
            custom_instructions=custom_instructions,
            additional_context=None,
            max_turns=10,
            voice=voice,
            style=style,
            verbosity=verbosity,
            enable_reflection=enable_reflection,
            max_reflection_attempts=DEFAULT_MAX_REFLECTION_ATTEMPTS,
            knowledge_bases=validated_kb_ids,
            max_conversation_messages=50,
            keep_messages=5,
            metadata=metadata,
            created_at=_created_at,
            updated_at=_created_at,
            is_active=True,
        )
        created = await db.create_agent(agent_config)

        try:
            await SubAgentService._create_agent_relationship(parent_agent_id, agent_id)
            await SubAgentService.sync_tool_assignment_rows(db, agent_id, selected_tool_names)

            # Apply exact requested resources using junction tables. Sequential
            # so a mid-batch failure stops further writes instead of leaving an
            # arbitrary subset committed with no clear retry boundary.
            await reconcile_agent_knowledge_bases(db, agent_id, validated_kb_ids)
            if validated_kb_ids:
                logger.debug(f"Assigned {len(validated_kb_ids)} KB IDs to sub-agent '{name}'")
            await reconcile_agent_skills(db, agent_id, validated_skill_ids)
            await reconcile_agent_artifacts(db, agent_id, validated_artifact_ids)
        except Exception:
            try:
                await db.delete_agent(agent_id)
            except Exception as cleanup_error:  # noqa: BLE001 - best-effort compensation
                logger.error(
                    f"Failed to clean up sub-agent '{agent_id}' after create failure: {cleanup_error}",
                    exc_info=True,
                )
            raise

        logger.info(f"Created dynamic sub-agent '{name}' (ID: {agent_id})")
        return created

    @staticmethod
    async def update_sub_agent(
        agent_id: str,
        updates: dict[str, Any],
        parent_agent_id: str | None = None,
    ) -> AgentConfig | None:
        """Update a sub-agent (database isolation ensures tenant ownership)."""
        db = await get_database()
        if parent_agent_id is not None:
            await SubAgentService.require_sub_agent(parent_agent_id, agent_id, include_disabled=True)

        agent = await db.get_agent(agent_id)
        if not agent:
            return None
        if agent.is_system_agent:
            raise PermissionError("Cannot edit system agents")

        updates = dict(updates)
        original_metadata = dict(agent.metadata or {})
        kb_update_requested = "knowledge_bases" in updates
        original_kb_ids: list[str] | None = None
        new_kb_ids: list[str] = []
        if kb_update_requested:
            original_kb_ids = await db.get_knowledge_bases(agent_id)
            new_kb_ids = await validate_knowledge_base_ids(db, updates.pop("knowledge_bases") or [])

        if "label" in updates:
            current_metadata = dict(updates.get("metadata") or original_metadata)
            label = updates.pop("label")
            if not isinstance(label, str):
                raise ValueError("label must be a string")
            if label:
                current_metadata["label"] = label
            else:
                current_metadata.pop("label", None)
            updates["metadata"] = current_metadata

        skill_update_requested = "skill_ids" in updates
        original_skill_ids: list[str] | None = None
        new_skill_ids: list[str] = []
        if skill_update_requested:
            original_skill_ids = await db.get_skills(agent_id)
            new_skill_ids = await validate_skill_ids(db, updates.pop("skill_ids") or [])
            current_metadata = dict(updates.get("metadata") or original_metadata)
            current_metadata["skill_ids"] = new_skill_ids
            updates["metadata"] = current_metadata

        artifact_update_requested = "artifact_ids" in updates
        original_artifact_ids: list[str] | None = None
        new_artifact_ids: list[str] = []
        if artifact_update_requested:
            original_artifact_ids = await db.get_artifacts(agent_id)
            new_artifact_ids = await validate_artifact_ids(db, updates.pop("artifact_ids") or [])
            current_metadata = dict(updates.get("metadata") or original_metadata)
            current_metadata["artifact_ids"] = new_artifact_ids
            updates["metadata"] = current_metadata

        tool_assignment_update_requested = "tool_assignments" in updates
        original_tool_assignments: list[str] = []
        new_tool_assignments: list[str] = []
        if "tool_assignments" in updates:
            current_metadata = dict(updates.get("metadata") or original_metadata)
            original_tool_assignments = list(current_metadata.get("tool_assignments") or [])
            new_tool_assignments = await validate_tool_names(db, updates.pop("tool_assignments"))
            current_metadata["tool_assignments"] = new_tool_assignments
            updates["metadata"] = current_metadata
            updates["tool_count"] = len(new_tool_assignments)

        if "require_approval" in updates:
            current_metadata = dict(updates.get("metadata") or original_metadata)
            require_approval = updates.pop("require_approval")
            if not isinstance(require_approval, bool):
                raise ValueError("require_approval must be a boolean")
            current_metadata["require_approval"] = require_approval
            updates["metadata"] = current_metadata

        if "llm_config" in updates:
            llm_config = updates["llm_config"]
            if llm_config is None:
                updates.pop("llm_config")
            else:
                incoming_llm_config = normalize_llm_config(llm_config)
                updates["llm_config"] = normalize_llm_config(
                    {**agent.llm_config, **incoming_llm_config},
                    defaults=DEFAULT_TOOL_LLM_CONFIG,
                )

        if "icon_color" in updates or "animation_type" in updates:
            current_metadata = dict(updates.get("metadata") or agent.metadata or {})
            if "icon_color" in updates:
                current_metadata["icon_color"] = updates.pop("icon_color")
            if "animation_type" in updates:
                current_metadata["animation_type"] = updates.pop("animation_type")
            updates["metadata"] = current_metadata

        updates["updated_at"] = utc_now_naive()
        kb_reconciled = False
        skills_reconciled = False
        artifacts_reconciled = False
        agent_updated = False
        try:
            # Handle knowledge_bases updates via junction table.
            if kb_update_requested:
                await reconcile_agent_knowledge_bases(db, agent_id, new_kb_ids)
                kb_reconciled = True
                logger.debug(f"Updated KB ID assignments for sub-agent '{agent_id}': {new_kb_ids}")
            if skill_update_requested:
                await reconcile_agent_skills(db, agent_id, new_skill_ids)
                skills_reconciled = True
                logger.debug(f"Updated skill ID assignments for sub-agent '{agent_id}': {new_skill_ids}")
            if artifact_update_requested:
                await reconcile_agent_artifacts(db, agent_id, new_artifact_ids)
                artifacts_reconciled = True
                logger.debug(f"Updated artifact ID assignments for sub-agent '{agent_id}': {new_artifact_ids}")

            updated = await db.update_agent(agent_id, updates)
            agent_updated = updated is not None
            if updated is not None and tool_assignment_update_requested:
                await SubAgentService.sync_tool_assignment_rows(
                    db,
                    agent_id,
                    new_tool_assignments,
                )
        except Exception:
            if kb_reconciled and original_kb_ids is not None:
                try:
                    await reconcile_agent_knowledge_bases(db, agent_id, original_kb_ids)
                except Exception as cleanup_error:  # noqa: BLE001 - best-effort compensation
                    logger.error(
                        f"Failed to restore KB IDs for sub-agent '{agent_id}' after update failure: {cleanup_error}",
                        exc_info=True,
                    )
            if skills_reconciled and original_skill_ids is not None:
                try:
                    await reconcile_agent_skills(db, agent_id, original_skill_ids)
                except Exception as cleanup_error:  # noqa: BLE001 - best-effort compensation
                    logger.error(
                        f"Failed to restore skill IDs for sub-agent '{agent_id}' after update failure: {cleanup_error}",
                        exc_info=True,
                    )
            if artifacts_reconciled and original_artifact_ids is not None:
                try:
                    await reconcile_agent_artifacts(db, agent_id, original_artifact_ids)
                except Exception as cleanup_error:  # noqa: BLE001 - best-effort compensation
                    logger.error(
                        f"Failed to restore artifact IDs for sub-agent '{agent_id}' after update failure: "
                        f"{cleanup_error}",
                        exc_info=True,
                    )
            if tool_assignment_update_requested and agent_updated:
                try:
                    await db.update_agent(
                        agent_id,
                        {
                            "metadata": original_metadata,
                            "tool_count": len(original_tool_assignments),
                            "updated_at": utc_now_naive(),
                        },
                    )
                    await SubAgentService.sync_tool_assignment_rows(db, agent_id, original_tool_assignments)
                except Exception as cleanup_error:  # noqa: BLE001 - best-effort compensation
                    logger.error(
                        f"Failed to restore tool assignments for sub-agent '{agent_id}' after update failure: "
                        f"{cleanup_error}",
                        exc_info=True,
                    )
            raise

        logger.info(f"Updated sub-agent '{agent.name}' (ID: {agent_id})")
        return updated

    @staticmethod
    async def sync_tool_assignment_rows(
        db: Any,
        agent_id: str,
        desired_tool_names: list[str],
    ) -> None:
        await db.replace_agent_tool_assignments(agent_id, desired_tool_names)

    @staticmethod
    async def delete_sub_agent(agent_id: str, parent_agent_id: str | None = None) -> bool:
        """Delete a sub-agent (database isolation ensures tenant ownership)."""
        db = await get_database()
        if parent_agent_id is not None:
            await SubAgentService.require_sub_agent(parent_agent_id, agent_id, include_disabled=True)

        agent = await db.get_agent(agent_id)
        if not agent:
            return False
        if agent.is_system_agent:
            raise PermissionError("Cannot delete system agents")

        success = await db.delete_agent(agent_id)
        if success:
            if parent_agent_id is not None:
                await SubAgentService._refresh_parent_sub_agent_count(parent_agent_id)
            logger.info(f"Deleted sub-agent '{agent.name}' (ID: {agent_id})")
        return success

    @staticmethod
    async def list_sub_agent_relationships(
        parent_agent_id: str,
        include_system_agents: bool = True,
        include_disabled: bool = False,
    ) -> list[tuple[AgentConfig, bool]]:
        """List sub-agent relationships assigned to a parent agent."""
        db = await get_database()
        async with db.async_session_factory() as session:
            stmt = (
                select(AgentModel, AgentSubagents.is_active)
                .join(AgentModel, AgentModel.id == AgentSubagents.child_id)
                .where(AgentSubagents.parent_id == parent_agent_id)
                .order_by(AgentSubagents.created_at, AgentSubagents.child_id)
            )
            if not include_disabled:
                stmt = stmt.where(AgentSubagents.is_active.is_(True))
            if not include_system_agents:
                stmt = stmt.where(AgentModel.is_system_agent.is_(False))
            result = await session.execute(stmt)
            return [(agent_model_to_config(agent), bool(enabled)) for agent, enabled in result.fetchall()]

    @staticmethod
    async def list_sub_agents(
        parent_agent_id: str,
        include_system_agents: bool = True,
        include_disabled: bool = False,
    ) -> list[AgentConfig]:
        """List sub-agents assigned to a parent agent in the current tenant."""
        relationships = await SubAgentService.list_sub_agent_relationships(
            parent_agent_id,
            include_system_agents=include_system_agents,
            include_disabled=include_disabled,
        )
        sub_agents = [agent for agent, _enabled in relationships]
        return sub_agents

    @staticmethod
    async def require_sub_agent(
        parent_agent_id: str,
        child_agent_id: str,
        *,
        include_disabled: bool = False,
    ) -> AgentConfig:
        """Return a child sub-agent only when it belongs to the given parent."""
        db = await get_database()
        parent_agent = await db.get_agent(parent_agent_id)
        if not parent_agent:
            raise LookupError(f"Parent agent '{parent_agent_id}' not found")

        child_agent = await db.get_agent(child_agent_id)
        if not child_agent:
            raise LookupError(f"Sub-agent '{child_agent_id}' not found")

        if not await SubAgentService.relationship_exists(
            parent_agent_id, child_agent_id, include_disabled=include_disabled
        ):
            raise LookupError(f"Sub-agent '{child_agent_id}' is not assigned to parent agent '{parent_agent_id}'")

        return child_agent

    @staticmethod
    async def relationship_exists(parent_id: str, child_id: str, *, include_disabled: bool = False) -> bool:
        """Return whether a parent-child relationship exists."""
        db = await get_database()
        async with db.async_session_factory() as session:
            active_clause = "" if include_disabled else " AND is_active = true"
            result = await session.execute(
                text(
                    "SELECT 1 FROM agent_subagents "
                    f"WHERE parent_id = :parent_id AND child_id = :child_id{active_clause} LIMIT 1"
                ),
                {"parent_id": parent_id, "child_id": child_id},
            )
            return result.first() is not None

    @staticmethod
    async def get_relationship_enabled(parent_id: str, child_id: str) -> bool | None:
        """Return the persisted enabled state for a parent-child relationship."""
        db = await get_database()
        async with db.async_session_factory() as session:
            result = await session.execute(
                text(
                    "SELECT is_active FROM agent_subagents "
                    "WHERE parent_id = :parent_id AND child_id = :child_id LIMIT 1"
                ),
                {"parent_id": parent_id, "child_id": child_id},
            )
            row = result.first()
            if row is None:
                return None
            return bool(row[0])

    @staticmethod
    def _cycle_lock_key(parent_id: str, child_id: str) -> str:
        """Order-independent advisory-lock key serializing both directions of a pair.

        A->B and B->A hash to the same key so concurrent inserts of opposing
        edges block each other and cannot both pass the cycle check.
        """
        low, high = sorted((parent_id, child_id))
        return f"subagent-cycle:{low}:{high}"

    @staticmethod
    async def would_create_cycle(parent_id: str, child_id: str, session: AsyncSession | None = None) -> bool:
        """Return whether adding parent -> child would create a relationship cycle.

        When ``session`` is provided the graph is read inside the caller's
        transaction so pending (uncommitted-but-locked) edges are observed.
        """
        if parent_id == child_id:
            return True

        if session is not None:
            return await SubAgentService._cycle_via_session(session, parent_id, child_id)

        db = await get_database()
        async with db.async_session_factory() as owned_session:
            return await SubAgentService._cycle_via_session(owned_session, parent_id, child_id)

    @staticmethod
    async def _cycle_via_session(session: AsyncSession, parent_id: str, child_id: str) -> bool:
        result = await session.execute(text("SELECT parent_id, child_id FROM agent_subagents WHERE is_active = true"))
        rows = result.fetchall()

        children_by_parent: dict[str, set[str]] = {}
        for row in rows:
            row_parent = str(row[0])
            row_child = str(row[1])
            children_by_parent.setdefault(row_parent, set()).add(row_child)

        to_visit = list(children_by_parent.get(child_id, set()))
        visited: set[str] = set()
        while to_visit:
            current = to_visit.pop()
            if current == parent_id:
                return True
            if current in visited:
                continue
            visited.add(current)
            to_visit.extend(children_by_parent.get(current, set()) - visited)

        return False

    @staticmethod
    async def _create_agent_relationship(parent_id: str, child_id: str) -> None:
        """Create parent-child relationship in agent_subagents table.

        The advisory lock, cycle check, and insert run in one transaction so two
        concurrent inserts of opposing edges serialize: the second observes the
        first's edge and the cycle invariant holds under concurrency.
        """
        db = await get_database()
        async with db.async_session_factory() as session:
            lock_key = SubAgentService._cycle_lock_key(parent_id, child_id)
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
                {"lock_key": lock_key},
            )
            logger.debug(
                f"Acquired sub-agent cycle lock {lock_key}",
                event="subagent.cycle_lock_acquired",
                data={"lock_key": lock_key, "parent_id": parent_id, "child_id": child_id, "operation": "create"},
            )
            if await SubAgentService.would_create_cycle(parent_id, child_id, session=session):
                raise ValueError("Sub-agent relationship would create a cycle")
            await session.execute(
                text(
                    "INSERT INTO agent_subagents (parent_id, child_id, is_active) "
                    "VALUES (:parent_id, :child_id, true) "
                    "ON CONFLICT (parent_id, child_id) DO UPDATE SET "
                    "is_active = true, updated_at = CURRENT_TIMESTAMP"
                ),
                {"parent_id": parent_id, "child_id": child_id},
            )
            await SubAgentService._write_parent_sub_agent_count(session, parent_id)
            await session.commit()

    @staticmethod
    async def set_relationship_enabled(parent_id: str, child_id: str, enabled: bool) -> bool:
        """Enable or disable an existing parent-child relationship.

        Re-enabling re-checks the cycle invariant under the same lock and
        transaction as the update so a concurrent opposing enable cannot race it.
        """
        db = await get_database()
        async with db.async_session_factory() as session:
            if enabled:
                lock_key = SubAgentService._cycle_lock_key(parent_id, child_id)
                await session.execute(
                    text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
                    {"lock_key": lock_key},
                )
                logger.debug(
                    f"Acquired sub-agent cycle lock {lock_key}",
                    event="subagent.cycle_lock_acquired",
                    data={"lock_key": lock_key, "parent_id": parent_id, "child_id": child_id, "operation": "enable"},
                )
                if await SubAgentService.would_create_cycle(parent_id, child_id, session=session):
                    raise ValueError("Sub-agent relationship would create a cycle")
            result = await session.execute(
                text(
                    "UPDATE agent_subagents "
                    "SET is_active = :enabled, updated_at = CURRENT_TIMESTAMP "
                    "WHERE parent_id = :parent_id AND child_id = :child_id"
                ),
                {"parent_id": parent_id, "child_id": child_id, "enabled": enabled},
            )
            if result.rowcount:
                await SubAgentService._write_parent_sub_agent_count(session, parent_id)
            await session.commit()
            return bool(result.rowcount)

    @staticmethod
    async def _refresh_parent_sub_agent_count(parent_id: str) -> None:
        db = await get_database()
        async with db.async_session_factory() as session:
            await SubAgentService._write_parent_sub_agent_count(session, parent_id)
            await session.commit()

    @staticmethod
    async def _write_parent_sub_agent_count(session, parent_id: str) -> None:
        await session.execute(
            text(
                "UPDATE agents SET sub_agent_count = ("
                "SELECT COUNT(*) FROM agent_subagents "
                "WHERE parent_id = :parent_id AND is_active = true"
                ") WHERE id = :parent_id"
            ),
            {"parent_id": parent_id},
        )
