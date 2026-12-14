# pyright: reportCallIssue=false, reportArgumentType=false
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast
import uuid

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from config.agent_execution import DEFAULT_MAX_TURNS
from framework.agent_configuration_errors import AgentConfigurationConflict
from framework.catalog.agent_mapping import agent_model_to_config
from framework.database import row_mapping
from framework.database._postgresql_helpers import _validate_agent_name
from framework.database.agent_definition_history import (
    agent_definition_document,
    retain_agent_definition_change,
)
from framework.database.catalog_locks import acquire_locks, agent_lock_key
from framework.database.migration_models import Agent
from framework.llm.tenant_resolver import tenant_model_resolver
from framework.models.agent_models import (
    SYSTEM_AGENT_OVERRIDDEN_FIELDS,
    AgentConfig,
)
from framework.observability.enhanced_logger import get_logger
from framework.observability.usage_context import is_reserved_usage_agent_name
from framework.utils.datetime_utils import utc_now_aware
from framework.utils.db_session import session_scope, write_scope
from framework.utils.retrieval_mode import DEFAULT_RETRIEVAL_MODE

if TYPE_CHECKING:
    from framework.database.postgresql import PostgreSQLSessionPool

logger = get_logger()


async def require_agent_name_available(
    session: AsyncSession,
    *,
    name: str,
    exclude_agent_id: str | None = None,
) -> None:
    """Enforce reserved and unique agent names within a tenant DB."""
    agent_name = _validate_agent_name(name)
    if is_reserved_usage_agent_name(agent_name):
        raise AgentConfigurationConflict(f"Agent name '{agent_name}' is reserved")

    stmt = select(Agent.id).where(func.lower(Agent.name) == agent_name.lower())
    if exclude_agent_id:
        stmt = stmt.where(Agent.id != exclude_agent_id)
    stmt = stmt.limit(1)

    existing_agent_id = (await session.execute(stmt)).scalar_one_or_none()
    if existing_agent_id:
        raise AgentConfigurationConflict(f"Agent name '{agent_name}' is already in use")


async def lock_agent_model_policy_in_session(session: AsyncSession) -> None:
    """Take the policy lock before any agent/resource locks in a selection write."""
    await tenant_model_resolver()._lock_model_policy_state_in_session(session)


@dataclass(frozen=True, slots=True)
class AgentDefinitionStore:
    db: PostgreSQLSessionPool

    async def get_agent(
        self, agent_id: str, *, session: AsyncSession | None = None, for_update: bool = False
    ) -> AgentConfig | None:
        """Get an agent by ID."""
        try:
            async with session_scope(self.db, session) as scoped_session:
                db_agent = await scoped_session.get(
                    Agent, agent_id, with_for_update=for_update, populate_existing=for_update
                )
                return agent_model_to_config(db_agent) if db_agent else None

        except SQLAlchemyError as e:
            e.add_note(f"Failed to get agent {agent_id}")
            raise

    async def get_agent_by_name(self, name: str, *, session: AsyncSession | None = None) -> AgentConfig | None:
        """Get an agent by name."""
        try:
            async with session_scope(self.db, session) as scoped:
                agent_name = _validate_agent_name(name)
                stmt = select(Agent).where(
                    func.lower(Agent.name) == agent_name.lower(),
                    Agent.live(),
                )
                result = await scoped.execute(stmt)
                db_agent = result.scalar_one_or_none()
                return agent_model_to_config(db_agent) if db_agent else None

        except SQLAlchemyError as e:
            e.add_note(f"Failed to get agent by name {name}")
            raise

    async def upsert_agent(
        self,
        agent_data: dict[str, Any],
        *,
        clear_none_keys: set[str] | None = None,
        preserve_system_overrides: bool = False,
        session: AsyncSession | None = None,
    ) -> AgentConfig:
        """
        Insert or update an agent based on agent_id or name.

        If agent_id is provided and exists, updates that agent.
        If name is provided and exists, updates that agent.
        Otherwise, creates a new agent.

        System bootstrap uses this path for code-owned defaults, which retain
        runtime model fallback. Admin model selections use create/update instead.

        Args:
            agent_data: Dictionary with agent fields. Must include either 'agent_id' or 'name'.
            clear_none_keys: Field keys whose explicit ``None`` values should clear existing DB values.

        Returns:
            The created or updated AgentConfig.
        """
        if "revision" in agent_data:
            raise ValueError("Agent definition revision is server-managed")
        if clear_none_keys is not None and (
            not isinstance(clear_none_keys, set) or any(not isinstance(key, str) for key in clear_none_keys)
        ):
            raise TypeError("clear_none_keys must be a set[str] when provided")

        try:
            async with write_scope(self.db, session) as session:
                await lock_agent_model_policy_in_session(session)
                db_agent = None

                # Try to find existing agent by ID first, then by name
                if agent_data.get("agent_id"):
                    db_agent = await session.get(Agent, agent_data["agent_id"])

                if not db_agent and agent_data.get("name"):
                    agent_name = _validate_agent_name(agent_data["name"])
                    stmt = select(Agent).where(func.lower(Agent.name) == agent_name.lower())
                    result = await session.execute(stmt)
                    db_agent = result.scalar_one_or_none()

                now = utc_now_aware()

                if db_agent:
                    await acquire_locks(session, [agent_lock_key(str(db_agent.id))])
                    await session.refresh(db_agent)
                    requested_name = agent_data.get("name")
                    if requested_name is not None:
                        agent_name = _validate_agent_name(requested_name)
                        agent_data["name"] = agent_name
                        if agent_name.lower() != (db_agent.name or "").lower():
                            await require_agent_name_available(
                                session,
                                name=agent_name,
                                exclude_agent_id=str(db_agent.id),
                            )

                    if preserve_system_overrides and cast(bool, db_agent.is_system_agent):
                        current_metadata = cast(dict[str, Any], db_agent.extra_metadata or {})
                        overridden = set(current_metadata.get(SYSTEM_AGENT_OVERRIDDEN_FIELDS, ()))
                        defaults = agent_data["metadata"]
                        agent_data = {key: value for key, value in agent_data.items() if key not in overridden}
                        agent_data["metadata"] = {
                            **current_metadata,
                            **{key: value for key, value in defaults.items() if key not in overridden},
                        }

                    # Bootstrap persists code-owned defaults, which may rely on
                    # runtime fallback (for example GPT defaults on a Bedrock-only
                    # installation). Admin selections use create/update instead.
                    # Keep the policy lock so bootstrap and removal still serialize.
                    # Update existing agent
                    before_definition = agent_definition_document(db_agent)
                    if agent_data.get("is_active") is not None:
                        db_agent.set_live(bool(agent_data["is_active"]))
                    row_mapping.apply_updates(
                        db_agent,
                        agent_data,
                        skip_keys={"agent_id", "created_at", "is_active"},
                        skip_none=True,
                        allow_none_keys=clear_none_keys,
                    )
                    retain_agent_definition_change(session, db_agent, before_definition, None)
                    # A cold worker may converge the same definition while a
                    # parent holds its execution-policy fingerprint.
                    if session.is_modified(db_agent, include_collections=False):
                        db_agent.updated_at = now
                        logger.debug(f"Updated agent '{db_agent.name}' (ID: {db_agent.id})")
                else:
                    # Create new agent

                    agent_id = agent_data.get("agent_id") or str(uuid.uuid4())
                    await acquire_locks(session, [agent_lock_key(str(agent_id))])
                    agent_name = _validate_agent_name(agent_data.get("name"))
                    await require_agent_name_available(session, name=agent_name)

                    db_agent = Agent(
                        id=agent_id,
                        name=agent_name,
                        description=agent_data.get("description"),
                        icon=agent_data.get("icon"),
                        created_by_user_id=agent_data.get("created_by_user_id"),  # Auth0 user ID string
                        is_system_agent=agent_data.get("is_system_agent", True),
                        sub_agent_count=agent_data.get("sub_agent_count", 0),
                        llm_config=agent_data.get("llm_config", {}),
                        additional_context=agent_data.get("additional_context"),
                        retrieval_mode=agent_data.get("retrieval_mode", DEFAULT_RETRIEVAL_MODE),
                        max_turns=agent_data.get("max_turns", DEFAULT_MAX_TURNS),
                        voice=agent_data.get("voice", "default"),
                        style=agent_data.get("style", "default"),
                        verbosity=agent_data.get("verbosity", "medium"),
                        prompt_chips=agent_data.get("prompt_chips"),
                        kb_retrieval_options=agent_data.get("kb_retrieval_options", {}),
                        keep_messages=agent_data.get("keep_messages", 5),
                        extra_metadata=agent_data.get("metadata"),
                        created_at=now,
                        updated_at=now,
                        archived_at=None if agent_data.get("is_active", True) else now,
                    )
                    session.add(db_agent)
                    logger.debug(f"Created agent '{db_agent.name}' (ID: {db_agent.id})")

                await session.flush()  # load server defaults (revision, timestamps) before the scope commits
                return agent_model_to_config(db_agent)

        except SQLAlchemyError as e:
            e.add_note("Failed to upsert agent")
            raise
