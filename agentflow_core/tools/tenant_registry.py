"""Load tenant assignments and synchronize the discovered system catalog."""

import asyncio
from collections import defaultdict
from collections.abc import Callable, Mapping
import json
from typing import Any, cast

from sqlalchemy import text
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.agent_tool_requirements import sync_agent_tool_requirements
from agentflow_core.catalog.agent_resource_tool_requirements import lock_catalog_resource_assignments
from agentflow_core.catalog.agent_tool_assignment_service import get_active_agent_tool_assignments
from agentflow_core.config.settings import AGENTFLOW_RUNTIME_CATALOG_SYNC_ENABLED
from agentflow_core.database import connection
from agentflow_core.database.catalog_locks import acquire_locks, agent_lock_key, tool_lock_key
from agentflow_core.database.connection import require_resolved_tenant_name
from agentflow_core.database.proposed_assignments import proposed_setup_scope
from agentflow_core.installation import contributions
from agentflow_core.integrations.availability import filter_required_integration_tools
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import exception_log_data
from agentflow_core.tools.assignment import SYSTEM_DEFAULT_ASSIGNMENT_SOURCE
from agentflow_core.tools.discovery import import_tool_modules
from agentflow_core.tools.integration_dependencies import integration_dependencies_to_dicts
from agentflow_core.tools.registry import GlobalToolRegistry, tool_registry
from agentflow_core.tools.tool import TOOL_RUNTIME_VISIBILITY_ALWAYS, TOOL_RUNTIME_VISIBILITY_VALUES, Tool
from agentflow_core.tools.tool_service import ToolService, tool_runtime_from_data
from agentflow_core.utils.db_session import session_scope, write_scope

logger = get_logger()

# The proposed configuration for a system-tool convergence: the registered definition
# merged with the operator-owned approval overrides, argument locks and system-value bindings preserved from the
# DB row.
# Shared by the SET clause and the change-detection guard so a no-op convergence
# leaves ``updated_at`` untouched (unconditional bumps busted every cached
# agent-tree fingerprint on every startup).
_SYSTEM_TOOL_MERGED_CONFIGURATION_SQL = """
    EXCLUDED.configuration
        || CASE
            WHEN tools.configuration ? 'require_approval'
            THEN jsonb_build_object('require_approval', tools.configuration->'require_approval')
            ELSE '{}'::jsonb
        END
        || CASE
            WHEN tools.configuration ? 'approval_timeout'
            THEN jsonb_build_object('approval_timeout', tools.configuration->'approval_timeout')
            ELSE '{}'::jsonb
        END
        || CASE
            WHEN tools.configuration ? 'locked_arguments'
            THEN jsonb_build_object('locked_arguments', tools.configuration->'locked_arguments')
            ELSE '{}'::jsonb
        END
        || CASE
            WHEN tools.configuration ? 'bound_arguments'
            THEN jsonb_build_object('bound_arguments', tools.configuration->'bound_arguments')
            ELSE '{}'::jsonb
        END
"""
# Only tools always visible to the model can be made unavailable in a workspace.
_SYSTEM_TOOL_AVAILABLE_SQL = """
    CASE
        WHEN EXCLUDED.configuration->>'runtime_visibility' IS DISTINCT FROM 'always' THEN true
        ELSE tools.available
    END
"""
# A registered tool is never archived: convergence restores a tool archived when it left the code.
_SYSTEM_TOOL_UPSERT_SQL = f"""
    INSERT INTO tools (id, name, description, configuration, source, available, is_public)
    SELECT gen_random_uuid(), spec.name, spec.description, spec.configuration, 'system', true, true
    FROM jsonb_to_recordset(CAST(:specs AS jsonb))
        AS spec(name text, description text, configuration jsonb)
    ON CONFLICT (name) DO UPDATE SET
        description = EXCLUDED.description,
        configuration = {_SYSTEM_TOOL_MERGED_CONFIGURATION_SQL},
        available = {_SYSTEM_TOOL_AVAILABLE_SQL},
        archived_at = NULL,
        updated_at = CURRENT_TIMESTAMP
    WHERE tools.source = 'system'
      AND (
        tools.description IS DISTINCT FROM EXCLUDED.description
        OR tools.configuration IS DISTINCT FROM ({_SYSTEM_TOOL_MERGED_CONFIGURATION_SQL})
        OR tools.available IS DISTINCT FROM ({_SYSTEM_TOOL_AVAILABLE_SQL})
        OR tools.archived_at IS NOT NULL
      )
"""  # noqa: S608  # QRY-5[module-constant]: only _SYSTEM_TOOL_MERGED_CONFIGURATION_SQL / _SYSTEM_TOOL_AVAILABLE_SQL constants


def _tool_runtime_visibility(tool: Tool) -> str:
    visibility = getattr(tool, "runtime_visibility", TOOL_RUNTIME_VISIBILITY_ALWAYS)
    if not isinstance(visibility, str) or visibility not in TOOL_RUNTIME_VISIBILITY_VALUES:
        return TOOL_RUNTIME_VISIBILITY_ALWAYS
    return visibility


class TenantToolState:
    """
    Per-tenant tool-agent assignments and user-created tools.

    Lazily loaded from the tenant's database on first access. Holds:
    - tenant_active_assignments: active tenant DB assignment rows
    - user_tools: user-created tools stored in the tenant's DB
    """

    def __init__(self, *, ensure_agents_registered: Callable[[], None]):
        self._ensure_agents_registered = ensure_agents_registered
        self._tenant_active_assignments: dict[str, set[str]] = defaultdict(set)  # tool_name -> {agent_names}
        self._user_tools: dict[str, Tool] = {}  # tool_name -> Tool
        self._loaded: bool = False
        # ``sync_system_tools_to_db`` refreshes assignments as part of its
        # convergence contract. Keep that result so startup bootstrap does not
        # immediately repeat the same full sync when lazy state loading begins.
        self._system_tool_sync_complete: bool = False
        self._load_lock = asyncio.Lock()
        self._system_tool_sync_lock = asyncio.Lock()

    async def _load_tool_assignments_from_db(self, db: Any) -> int:
        """Load tool-agent assignments from the tenant DB into memory.

        Inactive rows are intentionally absent: runtime needs only the active
        assignment set, while admin APIs read the full table directly.
        """
        with proposed_setup_scope(None):
            assignments_by_agent_id = await get_active_agent_tool_assignments(db)

        self._tenant_active_assignments.clear()
        assignment_count = 0
        for assignments in assignments_by_agent_id.values():
            for tool_name in assignments.tool_names:
                self._tenant_active_assignments[tool_name].add(assignments.agent_name)
                assignment_count += 1

        return assignment_count

    async def ensure_loaded(self) -> None:
        """Load tool-agent assignments and user-created tools from the current tenant's DB."""
        if self._loaded:
            return
        async with self._load_lock:
            if self._loaded:
                return

            db = await connection.get_database()
            if not db or not hasattr(db, "async_session_factory") or db.async_session_factory is None:
                logger.warning(
                    "Database not available for loading tenant tool state", event="tool.registry.database_unavailable"
                )
                return

            if not self._system_tool_sync_complete:
                if AGENTFLOW_RUNTIME_CATALOG_SYNC_ENABLED:
                    await self.ensure_system_tools_synced(db, raise_on_error=True)
                else:
                    await self._load_tool_assignments_from_db(db)
            try:
                assignment_count = self.active_tool_assignment_count()
                logger.debug(f"Loaded {assignment_count} tool-agent assignments for tenant")
            except (ValueError, TypeError, RuntimeError, SQLAlchemyError) as e:
                e.add_note("Failed to load tool assignments")
                raise

            # Load user-created tools from tools table
            try:
                user_tools = await ToolService.list_tools(include_system=False)

                if user_tools:
                    observations = []
                    for tool_data in user_tools:
                        try:
                            if not tool_data.runtime_available:
                                continue
                            tool = tool_runtime_from_data(tool_data)
                            self._user_tools[tool.name] = tool
                            observations.append((tool_data, False))
                        except (ValueError, TypeError, RuntimeError) as exc:
                            observations.append((tool_data, True))
                            logger.error(
                                f"Failed to load user tool {tool_data.name}",
                                event="tool.unloadable_excluded",
                                data={"tool_name": tool_data.name, "error_type": type(exc).__name__},
                            )
                            continue

                    await ToolService.record_runtime_load_results(observations)
                    logger.debug(f"Loaded {len(self._user_tools)} user-created tools for tenant")
            except (ValueError, TypeError, RuntimeError, SQLAlchemyError) as e:
                logger.warning(
                    "Error loading user tools",
                    event="tool.registry.user_tools_load_failed",
                    data=exception_log_data(e),
                )
                raise

            self._loaded = True

    async def sync_system_tools_to_db(self, db: Any, *, raise_on_error: bool = True) -> int:
        """Sync system tool definitions and bundled assignment defaults."""
        return await self._sync_system_tools_to_db(db, raise_on_error=raise_on_error)

    async def ensure_system_tools_synced(self, db: Any, *, raise_on_error: bool = True) -> int:
        """Converge system tools once until this tenant state is invalidated."""
        if self._system_tool_sync_complete:
            return 0

        async with self._system_tool_sync_lock:
            if self._system_tool_sync_complete:
                return 0
            return await self.sync_system_tools_to_db(db, raise_on_error=raise_on_error)

    async def _sync_system_tools_to_db(self, db: Any, *, raise_on_error: bool = True) -> int:
        """
        Sync code-based tool definitions and agent assignments to the DB.

        Tool decorators define system tools; the bundled agent manifest defines initial assignments. This:
        1. Inserts new system tools and updates system-owned fields
           (description, configuration) on existing system tools.
           User-created tools with the same name are never overwritten.
        2. Upserts seed-owned defaults without overwriting user-owned rows
        3. Deactivates system tools removed from code (source='system' only)

        Non-system tools are never touched.
        This is an idempotent convergence step; callers may invoke it whenever
        tenant registry state is loaded or invalidated.
        """

        self._ensure_agents_registered()
        discovery = import_tool_modules(raise_on_failure=raise_on_error)
        if discovery.failed_modules:
            logger.warning(
                "Skipping system tool sync because tool discovery was incomplete",
                event="tool.registry.sync_skipped_incomplete",
                data={"failed_modules": discovery.failed_modules},
            )
            return 0

        all_tools = tool_registry._code_tool_snapshot()

        try:
            active_tool_names = set(all_tools.keys())
            # Composition validates implementation names; this phase validates catalog availability.
            contributions.extension_contribution_registry.validate_agent_tool_defaults(
                registered_tool_names=active_tool_names
            )
            system_agent_tool_defaults = contributions.extension_contribution_registry.agent_tool_defaults()

            # Boundary: the sync commits before the registry reloads assignments from the database below.
            async with write_scope(db, None) as session:
                result = await session.execute(text("SELECT id, name FROM agents WHERE archived_at IS NULL"))
                agent_name_to_id = {row.name: str(row.id) for row in result.fetchall()}
                default_consumers_by_tool = {
                    tool_name: {
                        agent_name
                        for agent_name, default_names in system_agent_tool_defaults.items()
                        if tool_name in default_names and agent_name in agent_name_to_id
                    }
                    for tool_name in all_tools
                }

                await lock_catalog_resource_assignments(session, tool_names=default_consumers_by_tool.keys())
                await acquire_locks(
                    session,
                    [
                        *(agent_lock_key(agent_id) for agent_id in agent_name_to_id.values()),
                        *(tool_lock_key(tool_name) for tool_name in all_tools),
                    ],
                )

                # --- Upsert tool metadata ---
                tools_synced = await _upsert_system_tools(all_tools, session)

                system_tool_rows = await session.execute(
                    text("""
                        SELECT id::text, name FROM tools
                        WHERE source = 'system'
                          AND available = true
                          AND archived_at IS NULL
                          AND name = ANY(:active_names)
                    """),
                    {"active_names": list(active_tool_names)},
                )
                active_system_tools = {row.name: row.id for row in system_tool_rows.fetchall()}
                active_system_tool_names = set(active_system_tools)

                # Preserve user decisions and KB-owned grants. Unchanged defaults
                # keep their timestamps so a convergence does not invalidate runtimes.
                assignments_synced, reassignments_pruned = await _reconcile_system_assignments(
                    default_consumers_by_tool=default_consumers_by_tool,
                    session=session,
                    active_tool_names=active_tool_names,
                    db=db,
                    active_system_tool_names=active_system_tool_names,
                    agent_name_to_id=agent_name_to_id,
                    active_system_tools=active_system_tools,
                )

                # --- Prune system tools removed from code ---
                tools_pruned, assignments_pruned = await _prune_stale_system_tools(session, active_tool_names)

            await self._load_tool_assignments_from_db(db)
            self._system_tool_sync_complete = True
            sync_count = tools_synced + assignments_synced + tools_pruned + assignments_pruned + reassignments_pruned

            parts = []
            if tools_synced:
                parts.append(f"{tools_synced} tool definitions")
            if assignments_synced:
                parts.append(f"{assignments_synced} agent assignments")
            if tools_pruned:
                parts.append(f"{tools_pruned} stale tools archived")
            if assignments_pruned:
                parts.append(f"{assignments_pruned} stale assignments deactivated")
            if reassignments_pruned:
                parts.append(f"{reassignments_pruned} moved-tool assignments deactivated")
            if parts:
                logger.debug(f"Auto-synced tools to DB: {', '.join(parts)}")
            return sync_count
        except (ValueError, TypeError, RuntimeError, SQLAlchemyError) as e:
            logger.warning(
                "Failed to sync system tools to DB",
                event="tool.registry.sync_failed",
                data=exception_log_data(e),
            )
            if raise_on_error:
                raise
            return 0

    def _resolve_effective_tools_for_agent(
        self,
        agent_name: str,
        *,
        code_tools: Mapping[str, Tool],
    ) -> list[Tool]:
        """
        Return active catalog tools assigned to the agent.

        The bundled consumer manifest only creates seed-owned initial rows. Once persisted,
        ``agent_tools`` is the sole assignment authority for both system and
        user-created tools.
        """
        available_tools = []

        # The assignment snapshot already joins active catalog rows, so an
        # active assignment is the complete runtime authority for code tools.
        for tool_name, tool in code_tools.items():
            if agent_name in self._tenant_active_assignments.get(tool_name, set()):
                available_tools.append(tool)

        # Add user-created tools only when actively assigned to this agent.
        for tool_name, tool in self._user_tools.items():
            consuming_agents = self._tenant_active_assignments.get(tool_name, set())
            if agent_name in consuming_agents:
                available_tools.append(tool)

        return available_tools

    def get_user_tool(self, name: str) -> Tool | None:
        """Get a user-created tool by name."""
        return self._user_tools.get(name)

    def list_user_tools(self) -> list[Tool]:
        """Get all user-created tools for this tenant."""
        return list(self._user_tools.values())

    def active_tool_assignment_count(self) -> int:
        """Return the number of active tenant DB tool-agent assignment rows cached in memory."""
        return sum(len(agents) for agents in self._tenant_active_assignments.values())

    def invalidate(self) -> None:
        """Mark state as stale so it reloads on next access."""
        self._loaded = False
        self._system_tool_sync_complete = False
        self._tenant_active_assignments.clear()
        self._user_tools.clear()


async def _upsert_system_tools(all_tools, session) -> int:
    tools_synced = 0
    tool_specs = []
    for tool_name, tool in all_tools.items():
        runtime_visibility = _tool_runtime_visibility(tool)
        approval_config = getattr(tool, "approval_config", None)
        approval_payload = (
            approval_config.model_dump()
            if approval_config is not None and hasattr(approval_config, "model_dump")
            else None
        )
        config_payload = {
            # ``display_name`` is the decorator-time default
            # persisted alongside the tool config so the
            # tenant DB can rehydrate a Tool without the
            # Python class. Read back via
            # :func:`framework.tools.tool_service.tool_runtime_from_data`.
            "display_name": getattr(tool, "label", None),
            "tags": getattr(tool, "tags", []),
            "group": getattr(tool, "group", None),
            "icon": getattr(tool, "icon", None),
            "icon_color": getattr(tool, "icon_color", None),
            "icon_variant": getattr(tool, "icon_variant", None),
            "animation_type": getattr(tool, "animation_type", None),
            "timeline_source": getattr(tool, "timeline_source", None),
            "show_prompt_to_user": getattr(tool, "show_prompt_to_user", False),
            "show_in_timeline": getattr(tool, "show_in_timeline", True),
            "show_in_panel": getattr(tool, "show_in_panel", False),
            "evictable": bool(getattr(tool, "evictable", False)),
            "auth": tool.auth,
            "supports_async": tool.supports_async,
            "runtime_visibility": runtime_visibility,
            "integration_dependencies": integration_dependencies_to_dicts(
                getattr(tool, "integration_dependencies", ()),
                include_runtime_only=True,
            ),
            "require_approval": bool(approval_config and getattr(approval_config, "enabled", False)),
            "approval_timeout": getattr(approval_config, "timeout_seconds", None),
            "approval_config": approval_payload,
        }
        tool_specs.append(
            {
                "name": tool_name,
                "description": tool.description,
                "configuration": config_payload,
            }
        )
    for offset in range(0, len(tool_specs), 256):
        result = await session.execute(
            text(_SYSTEM_TOOL_UPSERT_SQL),
            {"specs": json.dumps(tool_specs[offset : offset + 256], default=str)},
        )
        tools_synced += cast(CursorResult[Any], result).rowcount or 0
    return tools_synced


async def _reconcile_system_assignments(
    *,
    default_consumers_by_tool,
    session,
    active_tool_names,
    db: Any,
    active_system_tool_names,
    agent_name_to_id,
    active_system_tools,
) -> tuple[int, int]:
    desired_assignments = [
        {"agent_id": agent_name_to_id[agent_name], "tool_id": active_system_tools[tool_name]}
        for tool_name, agent_names in default_consumers_by_tool.items()
        if tool_name in active_system_tool_names
        for agent_name in sorted(agent_names)
    ]
    assignments_synced = 0
    for offset in range(0, len(desired_assignments), 256):
        result = await session.execute(
            text("""
                            INSERT INTO agent_tools (agent_id, tool_id, config, assignment_source)
                            SELECT desired.agent_id, desired.tool_id, '{}'::jsonb, :assignment_source
                            FROM jsonb_to_recordset(CAST(:assignments AS jsonb))
                                AS desired(agent_id text, tool_id uuid)
                            ON CONFLICT (agent_id, tool_id) DO UPDATE SET
                                config = COALESCE(agent_tools.config, '{}'::jsonb)
                                    - 'disabled_reason' - '_managed_by_kb_capability',
                                archived_at = NULL,
                                updated_at = CURRENT_TIMESTAMP
                            WHERE agent_tools.assignment_source = :assignment_source
                              AND agent_tools.config->>'_managed_by_tool_requirement' IS DISTINCT FROM 'true'
                              AND COALESCE(agent_tools.config, '{}'::jsonb)->>'_managed_by_kb_capability'
                                  IS DISTINCT FROM 'true'
                              AND (agent_tools.archived_at IS NOT NULL
                                   OR agent_tools.config IS DISTINCT FROM (
                                       COALESCE(agent_tools.config, '{}'::jsonb)
                                       - 'disabled_reason' - '_managed_by_kb_capability'))
                        """),
            {
                "assignments": json.dumps(desired_assignments[offset : offset + 256]),
                "assignment_source": SYSTEM_DEFAULT_ASSIGNMENT_SOURCE,
            },
        )
        assignments_synced += cast(CursorResult[Any], result).rowcount or 0

    # Hard delete on purpose: these are system-managed seeded rows, not user data (CQ-093).
    result = await session.execute(
        text("""
                        DELETE FROM agent_tools at USING tools t
                        WHERE at.tool_id = t.id AND t.source = 'system' AND t.name = ANY(:active_names)
                          AND t.available = true AND t.archived_at IS NULL
                          AND at.assignment_source = :assignment_source
                          AND COALESCE(at.config, '{}'::jsonb)->>'_managed_by_kb_capability' IS DISTINCT FROM 'true'
                          AND at.config->>'_managed_by_tool_requirement' IS DISTINCT FROM 'true'
                          AND NOT EXISTS (
                              SELECT 1 FROM jsonb_to_recordset(CAST(:assignments AS jsonb))
                                  AS desired(agent_id text, tool_id uuid)
                              WHERE desired.agent_id = at.agent_id AND desired.tool_id = at.tool_id)
                        RETURNING at.agent_id
                    """),
        {
            "active_names": list(active_tool_names),
            "assignments": json.dumps(desired_assignments),
            "assignment_source": SYSTEM_DEFAULT_ASSIGNMENT_SOURCE,
        },
    )
    pruned_rows = result.fetchall()
    reassignments_pruned = len(pruned_rows)
    pruned_agent_ids = sorted({row.agent_id for row in pruned_rows})
    if pruned_agent_ids:
        # A pruned seed row may name a tool a capability of that agent still requires; re-grant it
        # in this transaction so the agent never commits a state without it.

        await sync_agent_tool_requirements(db, agent_ids=pruned_agent_ids, session=session)
    return assignments_synced, reassignments_pruned


async def _prune_stale_system_tools(session, active_tool_names) -> tuple[int, int]:
    tools_pruned = 0
    assignments_pruned = 0
    stale_rows = await session.execute(
        text("""
                        SELECT name FROM tools
                        WHERE source = 'system' AND archived_at IS NULL
                          AND NOT (name = ANY(:active_names))
                    """),
        {"active_names": list(active_tool_names)},
    )
    stale_names = [row.name for row in stale_rows.fetchall()]

    if stale_names:
        await acquire_locks(
            session,
            [tool_lock_key(tool_name) for tool_name in stale_names],
        )
        result = await session.execute(
            text("""
                            UPDATE tools
                            SET archived_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
                            WHERE source = 'system' AND archived_at IS NULL
                              AND name = ANY(:stale_names)
                        """),
            {"stale_names": stale_names},
        )
        tools_pruned = cast(CursorResult[Any], result).rowcount or 0

        # Hard delete on purpose: links to retired system tools are seeded rows, not user data (CQ-093).
        result = await session.execute(
            text("""
                            DELETE FROM agent_tools
                            WHERE tool_id IN (SELECT id FROM tools WHERE name = ANY(:stale_names))
                              AND assignment_source = :assignment_source
                              AND COALESCE(config, '{}'::jsonb)->>'_managed_by_kb_capability' IS DISTINCT FROM 'true'
                        """),
            {
                "stale_names": stale_names,
                "assignment_source": SYSTEM_DEFAULT_ASSIGNMENT_SOURCE,
            },
        )
        assignments_pruned = cast(CursorResult[Any], result).rowcount or 0
    return tools_pruned, assignments_pruned


class TenantToolRegistry:
    """Load and sync tenant tools against the same process-wide code tool registry."""

    def __init__(self, registry: GlobalToolRegistry, create_state: Callable[[], TenantToolState]):
        self._create_state = create_state
        self.registry = registry

    async def get_tenant_state(self) -> TenantToolState:
        """
        Get or create the TenantToolState for the current tenant.

        Lazily loads tool-agent assignments and user tools from the
        current tenant's database on first access.

        Returns:
            TenantToolState for the current tenant
        """
        tenant_key = require_resolved_tenant_name()

        with self.registry._tenant_lock:
            if tenant_key not in self.registry._tenant_states:
                self.registry._tenant_states[tenant_key] = self._create_state()

        state = self.registry._tenant_states[tenant_key]
        await state.ensure_loaded()
        return state

    async def sync_system_tools_to_db(self, db: Any, *, raise_on_error: bool = True) -> int:
        """Explicitly converge system tool rows and bundled defaults for the current tenant."""
        tenant_key = require_resolved_tenant_name()

        with self.registry._tenant_lock:
            if tenant_key not in self.registry._tenant_states:
                self.registry._tenant_states[tenant_key] = self._create_state()
            state = self.registry._tenant_states[tenant_key]

        return await state.sync_system_tools_to_db(db, raise_on_error=raise_on_error)

    async def reload_tenant_assignments(self, db: Any) -> None:
        """Re-read the current tenant's active assignments after a convergence outside the tool sync wrote grants."""
        tenant_key = require_resolved_tenant_name()
        with self.registry._tenant_lock:
            state = self.registry._tenant_states.get(tenant_key)
        if state is not None:
            await state._load_tool_assignments_from_db(db)

    async def ensure_system_tools_synced_to_db(self, db: Any, *, raise_on_error: bool = True) -> int:
        """Converge system tools on a runtime read when runtime sync is enabled."""
        if not AGENTFLOW_RUNTIME_CATALOG_SYNC_ENABLED:
            return 0
        tenant_key = require_resolved_tenant_name()

        with self.registry._tenant_lock:
            if tenant_key not in self.registry._tenant_states:
                self.registry._tenant_states[tenant_key] = self._create_state()
            state = self.registry._tenant_states[tenant_key]

        return await state.ensure_system_tools_synced(db, raise_on_error=raise_on_error)

    async def _tenant_code_tools(self, session: AsyncSession | None = None) -> dict[str, Tool]:
        """The code-defined tools by name, each under its ID in the current tenant's catalog when it has a row."""
        async with session_scope(await connection.get_database(), session) as read_session:
            rows = await read_session.execute(
                text("SELECT id::text, name FROM tools WHERE source = 'system' AND archived_at IS NULL")
            )
            catalog_ids = {row.name: row.id for row in rows.fetchall()}
        return {
            name: tool.with_catalog_id(catalog_ids[name]) if name in catalog_ids else tool
            for name, tool in self.registry._code_tool_snapshot().items()
        }

    async def get_effective_tools_for_agent(self, agent_name: str) -> list[Tool]:
        """
        Get all tools available to an agent in the current tenant.

        Combines global code-based tools with tenant-specific assignments
        and user-created tools.

        Args:
            agent_name: Name of the agent

        Returns:
            List of Tool instances available to this agent for the current tenant
        """
        tenant_state = await self.get_tenant_state()
        code_tools = await self._tenant_code_tools()
        tools = tenant_state._resolve_effective_tools_for_agent(
            agent_name,
            code_tools=code_tools,
        )

        return await filter_required_integration_tools(tools, tenant_id=require_resolved_tenant_name())

    async def list_tenant_tools(self, *, session: AsyncSession | None = None) -> list[Tool]:
        """Get the current tenant's catalog tools, including user-created tools, read in ``session`` when given."""
        tenant_state = await self.get_tenant_state()
        all_tools = list((await self._tenant_code_tools(session)).values())
        # Add user tools that aren't already in code tools
        code_names = {t.name for t in all_tools}
        for tool in tenant_state.list_user_tools():
            if tool.name not in code_names:
                all_tools.append(tool)
        return all_tools
