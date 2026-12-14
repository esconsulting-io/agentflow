"""Prompt block storage, snapshots and atomic configuration publication."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, NotRequired, Protocol, TypedDict, cast as typing_cast
import uuid

from sqlalchemy import (
    and_,
    exists,
    or_,
    select,
    true,
)
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from framework.database._mixin_contract import SessionHost
from framework.database.base import (
    PromptBlockData,
    PromptBlockReferenced,
    PromptBlockShadowMutation,
    PromptBlockUsageData,
    PromptConfigData,
    PromptRevisionConflict,
)
from framework.database.connection import resolved_tenant_name
from framework.database.migration_models import (
    Agent,
    PromptBlock,
    PromptConfig,
)
from framework.database.prompt_block_history import (
    PriorPromptBlockVersionValues,
    PromptBlockVersionValues,
    capture_prompt_block_history,
    persist_prompt_block_history,
)
from framework.database.prompt_block_ownership import validate_prompt_block_owners_in_session
from framework.identity.principal import AuthenticatedPrincipal
from framework.utils.datetime_utils import utc_now_aware
from framework.utils.db_session import session_scope, write_scope
from framework.utils.json_types import JsonObject


class PromptBlockSnapshot(TypedDict):
    owner_scope: NotRequired[dict[str, str] | None]
    block_id: str
    body: str | None
    description: str
    message: str
    type: str
    mode: str
    scope: str
    tags: list[str]
    order: int | None
    ttl: int | None


class PromptSnapshotSeed(TypedDict):
    agent_id: str
    block_ids: list[str]
    snapshot_blocks: list[PromptBlockSnapshot]
    actor_user_id: str | None
    configuration_source: str


class _CatalogRecorder(Protocol):
    async def __call__(
        self,
        session: AsyncSession,
        principal: AuthenticatedPrincipal,
        *,
        action: str,
        kind: str,
        resource_id: str,
        before: JsonObject | None,
        after: JsonObject | None,
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class PromptAudit:
    principal: AuthenticatedPrincipal
    record: _CatalogRecorder


@dataclass(frozen=True, slots=True)
class PromptStore:
    db: SessionHost

    # Prompt config operations
    async def get_prompt_config(
        self, agent_id: str, user_id: str | None, *, session: AsyncSession | None = None
    ) -> PromptConfigData | None:
        """Get a prompt config row for an agent/user scope."""
        try:
            async with session_scope(self.db, session) as scoped_session:
                stmt = select(PromptConfig).where(PromptConfig.agent_id == agent_id)
                if user_id is None:
                    stmt = stmt.where(PromptConfig.user_id.is_(None))
                else:
                    stmt = stmt.where(PromptConfig.user_id == user_id)
                result = await scoped_session.execute(stmt)
                db_config = result.scalar_one_or_none()
                return self._prompt_config_to_data(db_config) if db_config else None
        except SQLAlchemyError as e:
            e.add_note(f"Failed to get prompt config for agent_id={agent_id} user_id={user_id}")
            raise

    async def list_prompt_configs_with_defaults(
        self, user_id: str | None, *, session: AsyncSession | None = None
    ) -> list[PromptConfigData]:
        """List tenant defaults and, when requested, one user's overrides."""
        try:
            async with session_scope(self.db, session) as scoped:
                scope = (
                    PromptConfig.user_id.is_(None)
                    if user_id is None
                    else or_(PromptConfig.user_id.is_(None), PromptConfig.user_id == user_id)
                )
                stmt = select(PromptConfig).where(scope)
                result = await scoped.execute(stmt)
                return [self._prompt_config_to_data(row) for row in result.scalars().all()]
        except SQLAlchemyError as e:
            e.add_note(f"Failed to list prompt configs with defaults for user_id={user_id}")
            raise

    async def seed_agent_prompt_snapshot_in_session(
        self,
        session: AsyncSession,
        *,
        agent_id: str,
        block_ids: list[str],
        snapshot_blocks: list[PromptBlockSnapshot],
        actor_user_id: str | None,
        configuration_source: str = "system_default",
        replace_existing_composition: bool = False,
    ) -> int:
        """Create or converge an agent's prompt snapshot in one transaction."""
        # Concurrent bootstraps lock the stable parent row, so only one transaction can observe a missing seed.
        await session.execute(select(Agent.id).where(Agent.id == agent_id).with_for_update())
        config_result = await session.execute(
            select(PromptConfig).where(
                PromptConfig.agent_id == agent_id,
                PromptConfig.user_id.is_(None),
            )
        )
        config = config_result.scalar_one_or_none()
        owned_result = await session.execute(
            select(PromptBlock).where(
                PromptBlock.owner_agent_id == agent_id,
                PromptBlock.live(),
            )
        )
        owned_by_name = {row.name: row for row in owned_result.scalars().all()}
        snapshot_names = {block["block_id"] for block in snapshot_blocks}
        await validate_prompt_block_owners_in_session(
            session,
            [
                *[block.get("owner_scope") for block in snapshot_blocks],
                *[row.owner_scope for name, row in owned_by_name.items() if name in snapshot_names],
            ],
        )
        history = []
        changed = self._apply_agent_prompt_snapshot(
            session,
            history=history,
            agent_id=agent_id,
            block_ids=block_ids,
            snapshot_blocks=snapshot_blocks,
            actor_user_id=actor_user_id,
            configuration_source=configuration_source,
            config=config,
            owned_by_name=owned_by_name,
            replace_existing_composition=replace_existing_composition,
        )

        await persist_prompt_block_history(session, history)
        return changed

    async def seed_agent_prompt_snapshots_in_session(
        self, session: AsyncSession, snapshots: list[PromptSnapshotSeed]
    ) -> int:
        """Converge a validated catalog snapshot batch with bounded metadata reads."""
        if not snapshots:
            return 0
        agent_ids = [seed["agent_id"] for seed in snapshots]
        await session.execute(select(Agent.id).where(Agent.id.in_(agent_ids)).order_by(Agent.id).with_for_update())
        configs = (
            (
                await session.execute(
                    select(PromptConfig).where(PromptConfig.agent_id.in_(agent_ids), PromptConfig.user_id.is_(None))
                )
            )
            .scalars()
            .all()
        )
        configs_by_agent = {row.agent_id: row for row in configs}
        owned = (
            (
                await session.execute(
                    select(PromptBlock).where(PromptBlock.owner_agent_id.in_(agent_ids), PromptBlock.live())
                )
            )
            .scalars()
            .all()
        )
        owned_by_agent: dict[str, dict[str, PromptBlock]] = {agent_id: {} for agent_id in agent_ids}
        for row in owned:
            owned_by_agent[typing_cast(str, row.owner_agent_id)][row.name] = row
        owners = []
        for seed in snapshots:
            existing = owned_by_agent[seed["agent_id"]]
            for block in seed["snapshot_blocks"]:
                owners.append(block.get("owner_scope"))
                if block["block_id"] in existing:
                    owners.append(existing[block["block_id"]].owner_scope)
        await validate_prompt_block_owners_in_session(session, owners)
        history = []
        changed = sum(
            self._apply_agent_prompt_snapshot(
                session,
                history=history,
                **seed,
                config=configs_by_agent.get(seed["agent_id"]),
                owned_by_name=owned_by_agent[seed["agent_id"]],
            )
            for seed in snapshots
        )

        await persist_prompt_block_history(session, history)
        return changed

    def _apply_agent_prompt_snapshot(
        self,
        session: AsyncSession,
        *,
        agent_id: str,
        block_ids: list[str],
        snapshot_blocks: list[PromptBlockSnapshot],
        actor_user_id: str | None,
        configuration_source: str,
        config: PromptConfig | None,
        owned_by_name: dict[str, PromptBlock],
        history: list[tuple[PromptBlockVersionValues, PriorPromptBlockVersionValues | None]],
        replace_existing_composition: bool = False,
    ) -> int:
        now = utc_now_aware()
        changed = 0
        if config is None:
            session.add(
                PromptConfig(
                    id=uuid.uuid4(),
                    agent_id=agent_id,
                    user_id=None,
                    block_ids=block_ids,
                    custom_instructions=None,
                    configuration_source=configuration_source,
                    revision=1,
                    created_by_user_id=actor_user_id,
                    created_at=now,
                    updated_at=now,
                )
            )
            changed += 1
        elif (replace_existing_composition or typing_cast(str, config.configuration_source) == "system_default") and (
            typing_cast(list[str], config.block_ids) != block_ids
            or replace_existing_composition
            and typing_cast(str, config.configuration_source) != configuration_source
        ):
            config.block_ids = block_ids
            if replace_existing_composition:
                config.configuration_source = configuration_source
            config.updated_at = now
            config.revision += 1
            changed += 1
        for block in snapshot_blocks:
            block_id = block["block_id"]
            row = owned_by_name.get(block_id)
            if row is not None:
                next_values = {
                    "description": block["description"],
                    "message": block["message"],
                    "block_type": block["type"],
                    "mode": block["mode"],
                    "scope": block["scope"],
                    "tags": block["tags"],
                    "order_index": block["order"],
                    "ttl": block["ttl"],
                    "body": block["body"],
                    "available": True,
                }
                if all(getattr(row, field) == value for field, value in next_values.items()):
                    continue
                history.append(capture_prompt_block_history(row, actor_user_id))
                row.previous = self._prompt_block_previous_payload(row)
                for field, value in next_values.items():
                    setattr(row, field, value)
                row.created_by_user_id = actor_user_id
                row.updated_at = now
                row.revision += 1
                changed += 1
                continue
            session.add(
                PromptBlock(
                    id=uuid.uuid4(),
                    name=block_id,
                    owner_agent_id=agent_id,
                    owner_scope=block.get("owner_scope"),
                    description=block["description"],
                    message=block["message"],
                    block_type=block["type"],
                    mode=block["mode"],
                    scope=block["scope"],
                    tags=block["tags"],
                    order_index=block["order"],
                    ttl=block["ttl"],
                    agents=[],
                    body=block["body"],
                    previous=None,
                    available=True,
                    revision=1,
                    created_by_user_id=actor_user_id,
                    created_at=now,
                    updated_at=now,
                )
            )
            changed += 1
        return changed

    async def publish_tenant_prompt_config(
        self,
        *,
        agent_id: str,
        agent_name: str,
        block_ids: list[str],
        actor_user_id: str,
        expected_revision: int,
        block_mutations: list[PromptBlockShadowMutation],
        configuration_source: str = "tenant_custom",
        db_backed_block_ids: list[str],
        audit: PromptAudit | None = None,
        session: AsyncSession | None = None,
    ) -> PromptConfigData:
        """Atomically publish tenant composition plus agent-owned block shadows.

        ``db_backed_block_ids`` is the subset of ``block_ids`` that has no code
        registration and therefore must resolve to an active block row; the
        rows are verified inside this transaction so a concurrent delete
        cannot commit a composition referencing a deleted block.
        """
        if audit is not None:
            audit_principal = audit.principal

            if audit_principal.user_id != actor_user_id or audit_principal.tenant_name != resolved_tenant_name():
                raise ValueError("Prompt audit actor does not match the authenticated tenant and writer")
        history = []
        try:
            async with write_scope(self.db, session) as session:
                config_result = await session.execute(
                    select(PromptConfig)
                    .join(Agent, Agent.id == PromptConfig.agent_id)
                    .where(PromptConfig.agent_id == agent_id, PromptConfig.user_id.is_(None))
                    .with_for_update(of=(Agent, PromptConfig))
                )
                db_config = config_result.scalar_one_or_none()
                if db_config is None or typing_cast(int, db_config.revision) != expected_revision:
                    raise PromptRevisionConflict(
                        resource_id=agent_id,
                        current_revision=db_config.revision if db_config is not None else None,
                        last_updated=db_config.updated_at if db_config is not None else None,
                        updated_by=db_config.created_by_user_id if db_config is not None else None,
                    )

                if db_config.custom_instructions is not None:
                    raise ValueError(
                        "This saved configuration contains legacy instructions. Migrate them before publishing."
                    )

                owned_by_name = {}
                if block_mutations:
                    owned_result = await session.execute(
                        select(PromptBlock)
                        .where(
                            PromptBlock.name.in_([mutation["block_id"] for mutation in block_mutations]),
                            PromptBlock.owner_agent_id == agent_id,
                            PromptBlock.live(),
                        )
                        .order_by(PromptBlock.name)
                        .with_for_update()
                    )
                    owned_by_name = {row.name: row for row in owned_result.scalars().all()}
                audit_before = (
                    {
                        "revision": db_config.revision,
                        "block_ids": list(db_config.block_ids),
                        "mutated_block_ids": [mutation["block_id"] for mutation in block_mutations],
                        "configuration": self._prompt_config_to_data(db_config).model_dump(mode="json"),
                        "blocks": {
                            name: self._prompt_block_to_data(row).model_dump(mode="json")
                            for name, row in owned_by_name.items()
                        },
                    }
                    if audit is not None
                    else None
                )
                audit_rows = dict(owned_by_name)
                upserts = [mutation for mutation in block_mutations if mutation["action"] != "reset"]
                upsert_names = {mutation["block_id"] for mutation in upserts}
                await validate_prompt_block_owners_in_session(
                    session,
                    [
                        *[mutation.get("owner_scope") for mutation in upserts],
                        *[row.owner_scope for name, row in owned_by_name.items() if name in upsert_names],
                    ],
                )
                shared_revision_names = [
                    mutation["block_id"]
                    for mutation in upserts
                    if mutation["block_id"] not in owned_by_name and mutation.get("expected_revision") is not None
                ]
                shared_revisions = {}
                if shared_revision_names:
                    shared_result = await session.execute(
                        select(PromptBlock.name, PromptBlock.revision).where(
                            PromptBlock.name.in_(shared_revision_names),
                            PromptBlock.owner_agent_id.is_(None),
                            PromptBlock.live(),
                        )
                    )
                    shared_revisions = dict(typing_cast(Sequence[tuple[str, int]], shared_result.all()))
                now = utc_now_aware()
                changed = False
                for mutation in block_mutations:
                    block_id = mutation["block_id"]
                    row = owned_by_name.get(block_id)
                    mutation_revision = mutation.get("expected_revision")
                    if mutation["action"] == "reset":
                        if row is None or mutation_revision is None or row.revision != mutation_revision:
                            raise PromptRevisionConflict(
                                resource_id=block_id,
                                current_revision=row.revision if row is not None else None,
                                last_updated=row.updated_at if row is not None else None,
                                updated_by=row.created_by_user_id if row is not None else None,
                            )
                        history.append(capture_prompt_block_history(row, actor_user_id))
                        row.archived_at = now
                        row.available = False
                        row.revision += 1
                        row.updated_at = now
                        changed = True
                        continue

                    if row is None:
                        # First-time shadow creation: a client that CASes on the catalog sees the shared
                        # row's revision, so that revision is as valid as no expectation at all.
                        if mutation_revision is not None:
                            shared_revision = shared_revisions.get(block_id)
                            if mutation_revision != shared_revision:
                                raise PromptRevisionConflict(resource_id=block_id, current_revision=shared_revision)
                        row = PromptBlock(
                            id=uuid.uuid4(),
                            name=block_id,
                            owner_agent_id=agent_id,
                            owner_scope=mutation.get("owner_scope"),
                            description=mutation["description"],
                            message=mutation["message"],
                            block_type=mutation["type"],
                            mode=mutation["mode"],
                            scope=mutation["scope"],
                            tags=mutation["tags"],
                            order_index=mutation["order"],
                            ttl=mutation["ttl"],
                            agents=[],
                            body=mutation["body"],
                            previous=None,
                            available=mutation["available"],
                            revision=1,
                            created_by_user_id=actor_user_id,
                            created_at=now,
                            updated_at=now,
                        )
                        session.add(row)
                        audit_rows[block_id] = row
                        changed = True
                    else:
                        if mutation_revision is None or row.revision != mutation_revision:
                            raise PromptRevisionConflict(
                                resource_id=block_id,
                                current_revision=row.revision,
                                last_updated=row.updated_at,
                                updated_by=row.created_by_user_id,
                            )
                        next_values = {
                            "description": mutation["description"],
                            "message": mutation["message"],
                            "block_type": mutation["type"],
                            "mode": mutation["mode"],
                            "scope": mutation["scope"],
                            "tags": mutation["tags"],
                            "order_index": mutation["order"],
                            "ttl": mutation["ttl"],
                            "body": mutation["body"],
                            "available": mutation["available"],
                        }
                        if all(getattr(row, field) == value for field, value in next_values.items()):
                            continue
                        history.append(capture_prompt_block_history(row, actor_user_id))
                        row.previous = self._prompt_block_previous_payload(row)
                        row.description = mutation["description"]
                        row.message = mutation["message"]
                        row.block_type = mutation["type"]
                        row.mode = mutation["mode"]
                        row.scope = mutation["scope"]
                        row.tags = mutation["tags"]
                        row.order_index = mutation["order"]
                        row.ttl = mutation["ttl"]
                        row.body = mutation["body"]
                        row.available = mutation["available"]
                        row.created_by_user_id = actor_user_id
                        row.updated_at = now
                        row.revision += 1
                        changed = True

                if db_backed_block_ids:
                    resolved_result = await session.execute(
                        select(PromptBlock.name)
                        .where(
                            PromptBlock.name.in_(db_backed_block_ids),
                            PromptBlock.live(),
                            PromptBlock.available.is_(True),
                            or_(
                                PromptBlock.owner_agent_id == agent_id,
                                and_(
                                    PromptBlock.owner_agent_id.is_(None),
                                    or_(PromptBlock.agents == [], PromptBlock.agents.contains([agent_name])),
                                ),
                            ),
                        )
                        .with_for_update()
                    )
                    resolved_names = set(resolved_result.scalars().all())
                    missing = [name for name in db_backed_block_ids if name not in resolved_names]
                    if missing:
                        raise PromptRevisionConflict(resource_id=missing[0], current_revision=None)

                current_block_ids = typing_cast(list[str], db_config.block_ids)
                current_configuration_source = typing_cast(str, db_config.configuration_source)
                config_changed = current_block_ids != block_ids or current_configuration_source != configuration_source
                if config_changed or changed:
                    db_config.block_ids = block_ids
                    db_config.configuration_source = configuration_source
                    db_config.revision += 1
                    db_config.created_by_user_id = actor_user_id
                    db_config.updated_at = now
                    changed = True
                if changed:
                    await persist_prompt_block_history(session, history)
                    if audit is not None:
                        await session.flush()
                        await audit.record(
                            session,
                            audit.principal,
                            action="agent.prompt_configuration.publish",
                            kind="agent",
                            resource_id=agent_id,
                            before=audit_before,
                            after={
                                "revision": db_config.revision,
                                "block_ids": list(db_config.block_ids),
                                "mutated_block_ids": [mutation["block_id"] for mutation in block_mutations],
                                "configuration": self._prompt_config_to_data(db_config).model_dump(mode="json"),
                                "blocks": {
                                    name: self._prompt_block_to_data(row).model_dump(mode="json")
                                    for name, row in audit_rows.items()
                                },
                            },
                        )
                    await session.flush()  # load server defaults before the scope commits
                return self._prompt_config_to_data(db_config)
        except PromptRevisionConflict:
            raise
        except SQLAlchemyError as exc:
            exc.add_note(f"Failed to atomically publish prompt config for agent_id={agent_id}")
            raise

    # Prompt block operations
    async def read_prompt_block_impact(
        self,
        name: str,
        *,
        owner_agent_id: str | None = None,
        authorize: Callable[[PromptBlockData | None], None],
        session: AsyncSession | None = None,
    ) -> tuple[PromptBlockData | None, list[PromptBlockUsageData]]:
        """Authorize the definition, then enumerate references with one checkout."""
        async with session_scope(self.db, session) as scoped:
            result = await scoped.execute(
                select(PromptBlock).where(
                    PromptBlock.name == name,
                    PromptBlock.live(),
                    PromptBlock.owner_agent_id == owner_agent_id,
                )
            )
            db_block = result.scalar_one_or_none()
            block = self._prompt_block_to_data(db_block) if db_block is not None else None
            authorize(block)
            return block, await self._prompt_block_usage_rows(scoped, name, owner_agent_id=owner_agent_id)

    async def _prompt_block_usage_rows(
        self, session: AsyncSession, name: str, *, owner_agent_id: str | None
    ) -> list[PromptBlockUsageData]:
        shadow = exists().where(
            PromptBlock.name == name,
            PromptBlock.owner_agent_id == PromptConfig.agent_id,
            PromptBlock.live(),
        )
        result = await session.execute(
            select(Agent.id, Agent.name, shadow.label("has_override"))
            .join(PromptConfig, PromptConfig.agent_id == Agent.id)
            .where(PromptConfig.block_ids.contains([name]))
            .where(PromptConfig.agent_id == owner_agent_id if owner_agent_id is not None else true())
            .distinct()
            .order_by(Agent.name, Agent.id)
        )
        return [{"id": row.id, "name": row.name, "has_override": row.has_override} for row in result.all()]

    async def create_prompt_block(
        self,
        *,
        name: str,
        description: str,
        message: str,
        block_type: str,
        mode: str,
        scope: str,
        tags: list[str],
        order: int | None,
        ttl: int | None,
        agents: list[str],
        owner_agent_id: str | None = None,
        owner_scope: dict[str, str] | None = None,
        body: str | None,
        available: bool,
        created_by_user_id: str | None,
        session: AsyncSession | None = None,
    ) -> PromptBlockData:
        owns_session = session is None
        try:
            async with session_scope(self.db, session) as session:
                await validate_prompt_block_owners_in_session(session, [owner_scope])
                now = utc_now_aware()
                db_block = PromptBlock(
                    id=uuid.uuid4(),
                    name=name,
                    description=description,
                    message=message,
                    block_type=block_type,
                    mode=mode,
                    scope=scope,
                    tags=tags,
                    order_index=order,
                    ttl=ttl,
                    agents=agents,
                    owner_agent_id=owner_agent_id,
                    owner_scope=owner_scope,
                    body=body,
                    previous=None,
                    available=available,
                    revision=1,
                    created_by_user_id=created_by_user_id,
                    created_at=now,
                    updated_at=now,
                )
                session.add(db_block)
                await session.flush()
                if owns_session:
                    await session.commit()
                return self._prompt_block_to_data(db_block)
        except SQLAlchemyError as e:
            e.add_note(f"Failed to create prompt block {name!r}")
            raise

    async def get_prompt_block(
        self,
        name: str,
        owner_agent_id: str | None = None,
        *,
        session: AsyncSession | None = None,
        for_update: bool = False,
    ) -> PromptBlockData | None:
        try:
            async with session_scope(self.db, session) as session:
                stmt = select(PromptBlock).where(PromptBlock.name == name, PromptBlock.live())
                if owner_agent_id is None:
                    stmt = stmt.where(PromptBlock.owner_agent_id.is_(None))
                else:
                    stmt = stmt.where(PromptBlock.owner_agent_id == owner_agent_id)
                if for_update:
                    stmt = stmt.with_for_update()
                result = await session.execute(stmt)
                db_block = result.scalar_one_or_none()
                return self._prompt_block_to_data(db_block) if db_block else None
        except SQLAlchemyError as e:
            e.add_note(f"Failed to get prompt block {name!r}")
            raise

    async def list_prompt_blocks(
        self,
        agent_name: str | None = None,
        *,
        owner_agent_id: str | None = None,
        include_all_owned: bool = False,
        include_body: bool = True,
        include_previous: bool = True,
        session: AsyncSession | None = None,
    ) -> list[PromptBlockData]:
        try:
            async with session_scope(self.db, session) as scoped_session:
                stmt = (
                    select(PromptBlock)
                    .where(PromptBlock.live())
                    .order_by(PromptBlock.order_index.asc().nulls_last(), PromptBlock.name.asc())
                )
                if not include_body:
                    stmt = stmt.options(defer(PromptBlock.body, raiseload=True))
                if not include_previous:
                    stmt = stmt.options(defer(PromptBlock.previous, raiseload=True))
                if include_all_owned and (agent_name is not None or owner_agent_id is not None):
                    raise ValueError("include_all_owned cannot be combined with agent filters")
                if not include_all_owned:
                    ownership_predicate = (
                        PromptBlock.owner_agent_id.is_(None)
                        if owner_agent_id is None
                        else or_(PromptBlock.owner_agent_id.is_(None), PromptBlock.owner_agent_id == owner_agent_id)
                    )
                    stmt = stmt.where(ownership_predicate)
                if agent_name is not None:
                    shared_target = and_(
                        PromptBlock.owner_agent_id.is_(None),
                        or_(PromptBlock.agents == [], PromptBlock.agents.contains([agent_name])),
                    )
                    if owner_agent_id is None:
                        stmt = stmt.where(shared_target)
                    else:
                        stmt = stmt.where(or_(shared_target, PromptBlock.owner_agent_id == owner_agent_id))
                result = await scoped_session.execute(stmt)
                return [
                    self._prompt_block_to_data(row, include_body=include_body, include_previous=include_previous)
                    for row in result.scalars().all()
                ]
        except SQLAlchemyError as e:
            e.add_note(f"Failed to list prompt blocks for agent_name={agent_name!r}")
            raise

    async def update_prompt_block(
        self,
        name: str,
        updates: Mapping[str, object],
        *,
        owner_agent_id: str | None = None,
        expected_revision: int | None,
        session: AsyncSession | None = None,
        actor_user_id: str | None = None,
    ) -> PromptBlockData | None:
        """Update a block row. ``None`` means the row does not exist.

        A missing or mismatched revision raises ``PromptRevisionConflict`` carrying the
        actual current revision instead of forcing callers to re-fetch.
        """
        column_updates = {
            "description": "description",
            "message": "message",
            "type": "block_type",
            "block_type": "block_type",
            "mode": "mode",
            "scope": "scope",
            "tags": "tags",
            "order": "order_index",
            "ttl": "ttl",
            "agents": "agents",
            "body": "body",
            "available": "available",
        }
        owns_session = session is None
        try:
            async with session_scope(self.db, session) as session:
                stmt = select(PromptBlock).where(PromptBlock.name == name, PromptBlock.live())
                if owner_agent_id is None:
                    stmt = stmt.where(PromptBlock.owner_agent_id.is_(None))
                else:
                    stmt = stmt.where(PromptBlock.owner_agent_id == owner_agent_id)
                result = await session.execute(stmt.with_for_update())
                db_block = result.scalar_one_or_none()
                if db_block is None:
                    return None
                if typing_cast(int, db_block.revision) != expected_revision:
                    raise PromptRevisionConflict(
                        resource_id=name,
                        current_revision=db_block.revision,
                        last_updated=db_block.updated_at,
                        updated_by=db_block.created_by_user_id,
                    )
                history = [capture_prompt_block_history(db_block, actor_user_id)]
                db_block.previous = self._prompt_block_previous_payload(db_block)
                for key, value in updates.items():
                    column = column_updates.get(key)
                    if column is not None:
                        setattr(db_block, column, value)
                db_block.updated_at = utc_now_aware()
                db_block.revision += 1
                await persist_prompt_block_history(session, history)
                await session.flush()
                if owns_session:
                    await session.commit()
                return self._prompt_block_to_data(db_block)
        except PromptRevisionConflict:
            raise
        except SQLAlchemyError as e:
            e.add_note(f"Failed to update prompt block {name!r}")
            raise

    async def delete_prompt_block(
        self,
        name: str,
        *,
        owner_agent_id: str | None = None,
        expected_revision: int,
        session: AsyncSession | None = None,
    ) -> bool:
        """Soft-delete a block row. ``False`` means the row does not exist.

        A revision mismatch raises ``PromptRevisionConflict``. Prompt configs
        that still select the block — tenant defaults and per-user overrides
        alike — are re-checked inside the transaction and raise
        ``PromptBlockReferenced``, so a concurrent publish cannot commit a
        composition referencing the deleted block.
        """
        owns_session = session is None
        try:
            async with session_scope(self.db, session) as scoped_session:
                stmt = select(PromptBlock).where(PromptBlock.name == name, PromptBlock.live())
                if owner_agent_id is None:
                    stmt = stmt.where(PromptBlock.owner_agent_id.is_(None))
                else:
                    stmt = stmt.where(PromptBlock.owner_agent_id == owner_agent_id)
                result = await scoped_session.execute(stmt.with_for_update())
                db_block = result.scalar_one_or_none()
                if db_block is None:
                    return False
                if typing_cast(int, db_block.revision) != expected_revision:
                    raise PromptRevisionConflict(
                        resource_id=name,
                        current_revision=db_block.revision,
                        last_updated=db_block.updated_at,
                        updated_by=db_block.created_by_user_id,
                    )
                references_result = await scoped_session.execute(
                    select(PromptConfig.agent_id)
                    .distinct()
                    .where(PromptConfig.block_ids.contains([name]))
                    .where(PromptConfig.agent_id == owner_agent_id if owner_agent_id is not None else true())
                )
                references = sorted(references_result.scalars().all())
                if references:
                    raise PromptBlockReferenced(block_name=name, agent_ids=references)
                now = utc_now_aware()
                db_block.archived_at = now
                db_block.available = False
                db_block.updated_at = now
                await scoped_session.flush()
                if owns_session:
                    await scoped_session.commit()
                return True
        except (PromptRevisionConflict, PromptBlockReferenced):
            raise
        except SQLAlchemyError as e:
            e.add_note(f"Failed to delete prompt block {name!r}")
            raise

    def _prompt_config_to_data(self, db_config: PromptConfig) -> PromptConfigData:
        return PromptConfigData(
            id=str(db_config.id),
            agent_id=db_config.agent_id,
            user_id=db_config.user_id,
            block_ids=list(db_config.block_ids),
            custom_instructions=db_config.custom_instructions,
            configuration_source=typing_cast(
                Literal["system_default", "tenant_custom", "user_override"], db_config.configuration_source
            ),
            revision=db_config.revision,
            created_by_user_id=db_config.created_by_user_id,
            created_at=db_config.created_at,
            updated_at=db_config.updated_at,
        )

    def _prompt_block_to_data(
        self, db_block: PromptBlock, *, include_body: bool = True, include_previous: bool = True
    ) -> PromptBlockData:
        return PromptBlockData(
            id=str(db_block.id),
            name=db_block.name,
            description=db_block.description,
            message=typing_cast(Literal["system", "user"], db_block.message),
            type=typing_cast(Literal["static", "dynamic"], db_block.block_type),
            mode=typing_cast(Literal["cached", "real_time"], db_block.mode),
            scope=typing_cast(Literal["conversation", "turn"], db_block.scope),
            tags=list(db_block.tags),
            order=db_block.order_index,
            ttl=db_block.ttl,
            agents=list(db_block.agents),
            owner_agent_id=db_block.owner_agent_id,
            owner_scope=db_block.owner_scope,
            body=db_block.body if include_body else None,
            previous=dict(db_block.previous) if include_previous and db_block.previous is not None else None,
            available=db_block.available,
            revision=db_block.revision,
            created_by_user_id=db_block.created_by_user_id,
            created_at=db_block.created_at,
            updated_at=db_block.updated_at,
        )

    @staticmethod
    def _prompt_block_previous_payload(db_block: PromptBlock) -> dict[str, Any]:
        return {
            "description": db_block.description,
            "message": db_block.message,
            "type": db_block.block_type,
            "mode": db_block.mode,
            "scope": db_block.scope,
            "tags": list(db_block.tags),
            "order": db_block.order_index,
            "ttl": db_block.ttl,
            "agents": list(db_block.agents),
            "body": db_block.body,
            "available": db_block.available,
        }
