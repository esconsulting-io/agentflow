# pyright: reportCallIssue=false, reportArgumentType=false
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, cast
import uuid

from sqlalchemy import func, or_, select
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


def _require_unreserved_name(agent_name: str) -> None:
    if is_reserved_usage_agent_name(agent_name):
        raise AgentConfigurationConflict(f"Agent name '{agent_name}' is reserved")


async def require_agent_name_available(
    session: AsyncSession,
    *,
    name: str,
    exclude_agent_id: str | None = None,
) -> None:
    """Enforce reserved and unique agent names within a tenant DB."""
    agent_name = _validate_agent_name(name)
    _require_unreserved_name(agent_name)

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


async def _apply_agent_data(
    session: AsyncSession,
    db_agent: Agent,
    agent_data: dict[str, Any],
    *,
    clear_none_keys: set[str] | None,
    preserve_system_overrides: bool,
    now: datetime,
) -> None:
    """Update one locked agent row from ``agent_data``."""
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


def _new_agent(agent_id: str, agent_data: dict[str, Any], now: datetime) -> Agent:
    """Build the row of a new agent; the caller checks that its name is free."""
    agent_name = _validate_agent_name(agent_data.get("name"))
    _require_unreserved_name(agent_name)
    return Agent(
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
        """Insert or update one agent as :meth:`upsert_agents` does. Extensions call this."""
        [config] = await self.upsert_agents(
            [agent_data],
            clear_none_keys=clear_none_keys,
            preserve_system_overrides=preserve_system_overrides,
            session=session,
        )
        return config

    async def upsert_agents(
        self,
        agents_data: Sequence[dict[str, Any]],
        *,
        clear_none_keys: set[str] | None = None,
        preserve_system_overrides: bool = False,
        session: AsyncSession | None = None,
    ) -> list[AgentConfig]:
        """
        Insert or update agents in one transaction, in order.

        Each entry updates the agent with its agent_id, else the agent with its name in any
        case, and otherwise creates a new agent. Lookups and locks are one statement each for
        the whole batch, and only rows that changed are written.

        System bootstrap uses this path for code-owned defaults, which retain
        runtime model fallback. Admin model selections use create/update instead.

        Args:
            agents_data: Dictionaries with agent fields. Each must include either 'agent_id' or 'name'.
            clear_none_keys: Field keys whose explicit ``None`` values should clear existing DB values.

        Returns:
            The created or updated AgentConfig of every entry.
        """
        if any("revision" in agent_data for agent_data in agents_data):
            raise ValueError("Agent definition revision is server-managed")
        if clear_none_keys is not None and (
            not isinstance(clear_none_keys, set) or any(not isinstance(key, str) for key in clear_none_keys)
        ):
            raise TypeError("clear_none_keys must be a set[str] when provided")

        try:
            async with write_scope(self.db, session) as session:
                await lock_agent_model_policy_in_session(session)
                ids = [data["agent_id"] for data in agents_data if data.get("agent_id")]
                names = [_validate_agent_name(data["name"]).lower() for data in agents_data if data.get("name")]
                rows = await session.scalars(
                    select(Agent).where(or_(Agent.id.in_(ids), func.lower(Agent.name).in_(names)))
                )
                found = rows.all()
                by_id = {db_agent.id: db_agent for db_agent in found}
                by_name = {db_agent.name.lower(): db_agent for db_agent in found}
                # An entry names its row by id first, then by name in any case; without a row it is a new agent.
                targets = [
                    by_id.get(data.get("agent_id"))
                    or (by_name.get(_validate_agent_name(data["name"]).lower()) if data.get("name") else None)
                    or str(data.get("agent_id") or uuid.uuid4())
                    for data in agents_data
                ]
                await acquire_locks(
                    session,
                    [agent_lock_key(target if isinstance(target, str) else target.id) for target in targets],
                )
                # Refresh the rows now that their writers have finished, and see names taken in the meantime.
                rows = await session.scalars(
                    select(Agent)
                    .where(or_(Agent.id.in_(by_id), func.lower(Agent.name).in_(names)))
                    .execution_options(populate_existing=True)
                )
                locked = rows.all()
                locked_ids = {db_agent.id for db_agent in locked}
                taken_names = {db_agent.name.lower() for db_agent in locked}

                now = utc_now_aware()
                db_agents: list[Agent] = []
                for agent_data, target in zip(agents_data, targets, strict=True):
                    if isinstance(target, str):
                        db_agent = _new_agent(target, agent_data, now)
                        if db_agent.name.lower() in taken_names:
                            raise AgentConfigurationConflict(f"Agent name '{db_agent.name}' is already in use")
                        taken_names.add(db_agent.name.lower())
                        session.add(db_agent)
                        logger.debug(f"Created agent '{db_agent.name}' (ID: {db_agent.id})")
                    else:
                        db_agent = target
                        if db_agent.id not in locked_ids:
                            raise AgentConfigurationConflict("Agent was deleted while it was being updated")
                        await _apply_agent_data(
                            session,
                            db_agent,
                            agent_data,
                            clear_none_keys=clear_none_keys,
                            preserve_system_overrides=preserve_system_overrides,
                            now=now,
                        )
                    db_agents.append(db_agent)

                await session.flush()  # load server defaults (revision, timestamps) before the scope commits
                return [agent_model_to_config(db_agent) for db_agent in db_agents]

        except SQLAlchemyError as e:
            e.add_note("Failed to upsert agents")
            raise
