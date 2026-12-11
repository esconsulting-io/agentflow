"""Explicit source settings/prompt commits; assignments and shared definitions stay current."""

import json
from typing import Any, cast
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from framework.database.agent_definition_history import agent_definition_document
from framework.database.connection import get_database, resolved_tenant_name
from framework.database.migration_models import Agent, AgentDefinitionVersion, AgentLabSourceChange, PromptBlock
from framework.database.prompt_block_history import capture_prompt_block_history, persist_prompt_block_history
from framework.identity.authorization import principal_is_tenant_admin
from framework.identity.principal import AuthenticatedPrincipal
from framework.models.agent_lab_source_change import (
    AgentLabSourceChangeReceipt,
    RetainedSourceConfiguration,
    RetainedSourceSettings,
)
from framework.models.agent_models import SYSTEM_AGENT_OVERRIDDEN_FIELDS
from framework.models.enums import ExecutionType
from framework.models.evaluation_lab import AgentLabPromotionEvidence
from framework.prompts.catalog import build_agent_prompt_block_catalog, prompt_block_snapshots
from framework.services.catalog_audit_service import record_catalog_mutation
from framework.services.catalog_scope_policy import can_manage_catalog_owner, can_read_catalog_owner
from framework.services.evaluation_config_integrity import (
    capture_configuration,
    require_configuration_fingerprint,
)
from framework.services.execution_locks import acquire_locks, agent_lock_key
from framework.services.prompt_config_service import get_prompt_config_service, invalidate_prompt_block_caches
from framework.utils.datetime_utils import utc_now_aware
from framework.utils.db_session import session_scope, write_scope
from framework.utils.json_types import JsonObject


class SourceChangeConflict(ValueError):
    pass


def _require_actor(principal: AuthenticatedPrincipal) -> None:
    if principal.tenant_name != resolved_tenant_name():
        raise PermissionError("Source changes require the authenticated tenant")
    if principal.principal_kind != "human" or not principal_is_tenant_admin(principal):
        raise PermissionError("Source changes require a tenant administrator's explicit review")


_VALIDATION_FIELDS = frozenset(
    {
        "validation_run_id",
        "validation_candidate_position",
        "validation_question_count",
        "validation_trials_per_question",
    }
)


def source_change_receipt(row: Any) -> AgentLabSourceChangeReceipt:
    evidence = AgentLabPromotionEvidence.model_validate(row.validation)
    return AgentLabSourceChangeReceipt(
        **{
            name: getattr(row, name)
            for name in AgentLabSourceChangeReceipt.model_fields
            if name not in _VALIDATION_FIELDS
        },
        validation_run_id=evidence.validated.run_id,
        validation_candidate_position=evidence.validated.candidate_position,
        validation_question_count=len(evidence.validated.questions),
        validation_trials_per_question=evidence.trials_per_question,
    )


def _require_prompt_read(configuration: RetainedSourceConfiguration, principal: AuthenticatedPrincipal) -> None:
    if any(not can_read_catalog_owner(block.owner_scope, principal) for block in configuration.owned_prompt_blocks):
        raise PermissionError("The current scope cannot review the source's retained prompt definitions")


_SOURCE_STATE = text("""
    SELECT jsonb_build_object(
        'tool_ids', COALESCE((SELECT jsonb_agg(tool_id::text ORDER BY tool_id)
            FROM agent_tools WHERE agent_id=:id AND archived_at IS NULL), '[]'::jsonb),
        'knowledge_base_ids', COALESCE((SELECT jsonb_agg(knowledge_base_id::text ORDER BY knowledge_base_id)
            FROM agent_knowledge_bases WHERE agent_id=:id AND archived_at IS NULL), '[]'::jsonb),
        'skill_ids', COALESCE((SELECT jsonb_agg(skill_id::text ORDER BY skill_id)
            FROM agent_skills WHERE agent_id=:id AND archived_at IS NULL), '[]'::jsonb),
        'artifact_ids', COALESCE((SELECT jsonb_agg(artifact_id::text ORDER BY artifact_id)
            FROM agent_artifacts WHERE agent_id=:id AND archived_at IS NULL), '[]'::jsonb),
        'block_ids', (SELECT to_jsonb(block_ids) FROM prompt_configs WHERE agent_id=:id AND user_id IS NULL),
        'prompt_configuration_source', (SELECT configuration_source
            FROM prompt_configs WHERE agent_id=:id AND user_id IS NULL),
        'owned_prompt_blocks', COALESCE((SELECT jsonb_agg(jsonb_build_object(
            'block_id',name,'body',body,'description',description,'message',message,'type',block_type,
            'mode',mode,'scope',scope,'tags',tags,'order',order_index,'ttl',ttl,'owner_scope',owner_scope,
            'available',available) ORDER BY name) FROM prompt_blocks
            WHERE owner_agent_id=:id AND archived_at IS NULL),'[]'::jsonb),
        'personal_composition', EXISTS(SELECT FROM prompt_configs WHERE agent_id=:id AND user_id=:user)
    )
""")


async def _state(
    session: AsyncSession, agent: Any, user_id: str, role: ExecutionType
) -> tuple[RetainedSourceConfiguration, bool]:
    state = (await session.execute(_SOURCE_STATE, {"id": agent.id, "user": user_id})).scalar_one()
    personal = state.pop("personal_composition")
    state["execution_role"] = role.value
    if state["block_ids"] is None:
        raise SourceChangeConflict("Save the source's prompt composition before applying a Lab change")
    state["settings"] = {key: getattr(agent, key) for key in RetainedSourceSettings.model_fields}
    state["system_overridden_fields"] = agent.metadata.get(SYSTEM_AGENT_OVERRIDDEN_FIELDS) if agent.metadata else None
    try:
        return RetainedSourceConfiguration.model_validate(state), personal
    except ValidationError as exc:
        raise SourceChangeConflict("The source's stored settings or prompts are invalid") from exc


async def _locked_agent(db, session: AsyncSession, agent_id: str):
    await db.lock_agent_model_policy_in_session(session)
    await acquire_locks(session, [agent_lock_key(agent_id)])
    agent = await db.get_agent(agent_id, session=session, for_update=True)
    if agent is None or not agent.is_active:
        raise SourceChangeConflict("The source agent no longer exists")
    return agent


async def _write_settings(db, session, agent, settings: RetainedSourceSettings, principal, *, restoring: bool):
    old_revision = agent.revision
    before = agent_definition_document(await session.get(Agent, agent.id))
    current = RetainedSourceSettings(**{key: getattr(agent, key) for key in RetainedSourceSettings.model_fields})
    old_settings = current.model_dump(mode="python")
    changes = {key: value for key, value in settings.model_dump(mode="python").items() if value != old_settings[key]}
    await db._update_agent_in_session(
        session,
        agent.id,
        changes,
        expected_revision=old_revision,
        actor_user_id=principal.user_id,
        admin_settings_update=not restoring,
    )
    row: Any = await session.get(Agent, agent.id)
    if row.revision == old_revision:
        # Prompt-only changes still need one source version, without inventing settings changes.
        if not row.is_system_agent:
            session.add(
                AgentDefinitionVersion(
                    agent_id=agent.id, revision=old_revision, document=before, superseded_by_user_id=principal.user_id
                )
            )
        row.revision += 1
    await session.flush()
    return await db.get_agent(agent.id, session=session)


async def get_source_change(
    agent_id: str, change_id: str, principal: AuthenticatedPrincipal, *, session: AsyncSession | None = None
) -> Any:
    _require_actor(principal)
    async with session_scope(await get_database(), session) as read_session:
        row = await read_session.scalar(
            select(AgentLabSourceChange).where(
                AgentLabSourceChange.id == change_id, AgentLabSourceChange.agent_id == agent_id
            )
        )
        if row is not None:
            _require_prompt_read(RetainedSourceConfiguration.model_validate(row.before_configuration), principal)
            _require_prompt_read(RetainedSourceConfiguration.model_validate(row.after_configuration), principal)
        return row


async def load_source_change_evidence(
    agent_id: str, change_id: str, principal, *, session: AsyncSession | None = None
) -> AgentLabPromotionEvidence | None:
    _require_actor(principal)
    async with session_scope(await get_database(), session) as read_session:
        evidence = await read_session.scalar(
            select(AgentLabSourceChange.validation).where(
                AgentLabSourceChange.agent_id == agent_id, AgentLabSourceChange.id == change_id
            )
        )
    return AgentLabPromotionEvidence.model_validate(evidence) if evidence is not None else None


async def source_change_replay(
    agent_id: str, request_id: UUID, request_sha256: str, principal, *, session: AsyncSession | None = None
):
    _require_actor(principal)
    async with session_scope(await get_database(), session) as read_session:
        row: Any = await read_session.scalar(
            select(AgentLabSourceChange).where(
                AgentLabSourceChange.agent_id == agent_id, AgentLabSourceChange.request_id == str(request_id)
            )
        )
        if row is not None and row.request_sha256 != request_sha256:
            raise SourceChangeConflict("This source-change request was already used for another selection")
        if row is None:
            return None
        result = source_change_receipt(row)
        block_ids = set(row.before_configuration["block_ids"]) | set(row.after_configuration["block_ids"])
    # Explicit POST recovery also heals a process interruption after the SQL commit.
    await invalidate_prompt_block_caches(block_ids, tenant_name=principal.tenant_name)
    return result


async def source_changes_for_session(
    session_id: str, *, session: AsyncSession | None = None
) -> list[AgentLabSourceChangeReceipt]:
    columns = [
        getattr(AgentLabSourceChange, name)
        for name in AgentLabSourceChangeReceipt.model_fields
        if name not in _VALIDATION_FIELDS
    ]
    proof = AgentLabSourceChange.validation
    columns.extend(
        [
            proof["validated"]["run_id"].astext.label("validation_run_id"),
            proof["validated"]["candidate_position"].as_integer().label("validation_candidate_position"),
            func.jsonb_array_length(proof["validated"]["questions"]).label("validation_question_count"),
            proof["trials_per_question"].as_integer().label("validation_trials_per_question"),
        ]
    )
    async with session_scope(await get_database(), session) as read_session:
        rows = await read_session.execute(
            select(*columns)
            .where(AgentLabSourceChange.session_id == session_id)
            .order_by(AgentLabSourceChange.created_at.desc(), AgentLabSourceChange.id.desc())
            .limit(25)
        )
        return [AgentLabSourceChangeReceipt.model_validate(dict(row._mapping)) for row in rows]


async def apply_source_change(
    *,
    agent_id: str,
    expected_revision: int,
    request_id: UUID,
    request_sha256: str,
    settings: RetainedSourceSettings,
    block_ids: list[str] | None,
    block_mutations: list[JsonObject],
    source_fingerprint: str,
    evidence: AgentLabPromotionEvidence,
    selected_tools: list[str] | None,
    skills: list[str] | None,
    artifacts: list[str] | None,
    principal: AuthenticatedPrincipal,
    role: ExecutionType,
    session: AsyncSession | None = None,
) -> AgentLabSourceChangeReceipt:
    """Apply a validated Lab change to its source agent in one REPEATABLE READ transaction.

    A caller that passes ``session`` must hand over a transaction that has run no statement yet (the isolation
    level is set first), owns the commit, and invalidates the prompt block caches for ``block_ids`` after it
    commits. A serialization failure then propagates unchanged: the caller's transaction is aborted, so the
    replay recovery only runs for the transaction this function owns.
    """
    _require_actor(principal)
    if evidence.source_agent_id != agent_id:
        raise SourceChangeConflict("The validation belongs to another source agent")
    db = await get_database()
    try:
        async with write_scope(db, session) as write_session:
            await write_session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
            agent = await _locked_agent(db, write_session, agent_id)
            existing: Any = await write_session.scalar(
                select(AgentLabSourceChange).where(
                    AgentLabSourceChange.agent_id == agent_id, AgentLabSourceChange.request_id == str(request_id)
                )
            )
            if existing is not None:
                if existing.request_sha256 != request_sha256:
                    raise SourceChangeConflict("This request identity belongs to another source change")
                return source_change_receipt(existing)
            if agent.revision != expected_revision:
                raise SourceChangeConflict("The source version changed. Reload it before applying this improvement")
            await require_configuration_fingerprint(
                agent_id, principal.user_id, source_fingerprint, session=write_session
            )
            before, personal = await _state(write_session, agent, principal.user_id, role)
            if block_ids is None:  # No effective composition; _state rejects a missing shared one the same way.
                raise SourceChangeConflict("Save the source's prompt composition before applying a Lab change")
            _require_prompt_read(before, principal)
            if personal:
                raise SourceChangeConflict("Source apply requires the shared prompt composition; create a fork instead")
            for selected, current in (
                (selected_tools, before.tool_ids),
                (skills, before.skill_ids),
                (artifacts, before.artifact_ids),
            ):
                if selected is not None and set(selected) != set(current):
                    raise SourceChangeConflict("Resource assignment changes require creating a fork")
            frozen_before = await capture_configuration(agent_id, principal.user_id, session=write_session)
            prompt_service = await get_prompt_config_service()
            _, projected = await prompt_service.preview_tenant_prompt_state(
                agent_id=agent_id,
                agent_name=agent.name,
                role=role,
                block_ids=block_ids,
                block_mutations=block_mutations,
                session=write_session,
            )
            catalog = build_agent_prompt_block_catalog(
                agent_name=agent.name, owner_agent_id=agent_id, role=role, db_prompt_blocks=projected
            )
            snapshots = prompt_block_snapshots(catalog, block_ids)
            if block_mutations or block_ids != before.block_ids:
                mutated_names = {mutation["block_id"] for mutation in block_mutations}
                await db.seed_agent_prompt_snapshot_in_session(
                    write_session,
                    agent_id=agent_id,
                    block_ids=block_ids,
                    snapshot_blocks=[block for block in snapshots if block["block_id"] in mutated_names],
                    actor_user_id=principal.user_id,
                    configuration_source="tenant_custom",
                    replace_existing_composition=True,
                )
            updated = await _write_settings(db, write_session, agent, settings, principal, restoring=False)
            after, _ = await _state(write_session, updated, principal.user_id, role)
            frozen_after = await capture_configuration(agent_id, principal.user_id, session=write_session)
            row = AgentLabSourceChange(
                id="lab_source_change_" + uuid4().hex,
                agent_id=agent_id,
                request_id=str(request_id),
                request_sha256=request_sha256,
                actor_user_id=principal.user_id,
                session_id=evidence.session_id,
                candidate_id=evidence.candidate_id,
                message_id=evidence.message_id,
                before_revision=expected_revision,
                after_revision=updated.revision,
                before_configuration=before.model_dump(mode="json"),
                after_configuration=after.model_dump(mode="json"),
                before_fingerprint=frozen_before.fingerprint,
                after_fingerprint=frozen_after.fingerprint,
                validation=evidence.model_dump(mode="json"),
                created_at=utc_now_aware(),
            )
            write_session.add(row)
            await record_catalog_mutation(
                write_session,
                principal,
                action="agent.lab_apply",
                kind="agent",
                resource_id=agent_id,
                before={"revision": expected_revision, "fingerprint": frozen_before.fingerprint},
                after={"revision": updated.revision, "fingerprint": frozen_after.fingerprint},
            )
            await write_session.flush()
            result = source_change_receipt(row)
    except DBAPIError as exc:
        if session is None and getattr(exc.orig, "sqlstate", None) == "40001":
            replay = await source_change_replay(agent_id, request_id, request_sha256, principal)
            if replay is not None:
                return replay
            raise SourceChangeConflict("The source changed concurrently; reload before applying it") from exc
        raise
    if session is None:
        await invalidate_prompt_block_caches(set(block_ids), tenant_name=principal.tenant_name)
    return result


async def _rollback_source_change(
    *,
    agent_id: str,
    change_id: str,
    request_id: UUID,
    expected_revision: int,
    expected_fingerprint: str,
    principal: AuthenticatedPrincipal,
    session: AsyncSession | None = None,
):
    """Restore a source change's retained configuration in one REPEATABLE READ transaction.

    A joining caller hands over a transaction that has run no statement yet, owns the commit and invalidates the
    restored prompt blocks' caches after it commits; this function invalidates them only for its own transaction.
    """
    _require_actor(principal)
    db = await get_database()
    async with write_scope(db, session) as write_session:
        await write_session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        agent = await _locked_agent(db, write_session, agent_id)
        row: Any = await write_session.scalar(
            select(AgentLabSourceChange)
            .where(AgentLabSourceChange.id == change_id, AgentLabSourceChange.agent_id == agent_id)
            .with_for_update()
        )
        if row is None:
            raise SourceChangeConflict("The source-change receipt no longer exists")
        if row.rolled_back_at is not None:
            if (
                row.rollback_request_id != str(request_id)
                or expected_revision != row.after_revision
                or expected_fingerprint != row.after_fingerprint
            ):
                raise SourceChangeConflict("This source change was already rolled back")
            return source_change_receipt(row)
        current = await capture_configuration(agent_id, principal.user_id, session=write_session)
        if agent.revision != expected_revision or current.fingerprint != expected_fingerprint:
            raise SourceChangeConflict("The source changed. Review its current version before rolling back")
        if current.fingerprint != row.after_fingerprint:
            raise SourceChangeConflict("Only the exact applied source configuration can be rolled back")
        before = RetainedSourceConfiguration.model_validate(row.before_configuration)
        after = RetainedSourceConfiguration.model_validate(row.after_configuration)
        _require_prompt_read(before, principal)
        _require_prompt_read(after, principal)
        role = ExecutionType(after.execution_role)
        actual, personal = await _state(write_session, agent, principal.user_id, role)
        if personal or actual != after:
            raise SourceChangeConflict("The source configuration changed since this improvement")
        names = {block.block_id for block in before.owned_prompt_blocks}
        retiring: list[Any] = list(
            (
                await write_session.scalars(
                    select(PromptBlock).where(
                        PromptBlock.owner_agent_id == agent_id,
                        PromptBlock.live(),
                        PromptBlock.name.not_in(names),
                    )
                )
            ).all()
        )
        await persist_prompt_block_history(
            write_session, [capture_prompt_block_history(block, principal.user_id) for block in retiring]
        )
        for block in retiring:
            if not can_manage_catalog_owner(block.owner_scope, principal):
                raise PermissionError("The current scope cannot roll back this owned prompt block")
            retired_at = utc_now_aware()
            block.archived_at = retired_at
            block.revision += 1
            block.updated_at = retired_at
        await write_session.flush()
        previous_by_name = {block.block_id: block for block in after.owned_prompt_blocks}
        restoring_blocks = [
            block for block in before.owned_prompt_blocks if previous_by_name.get(block.block_id) != block
        ]
        snapshots = [
            cast(Any, block.model_dump(exclude={"available"}, exclude_none=False)) for block in restoring_blocks
        ]
        await db.seed_agent_prompt_snapshot_in_session(
            write_session,
            agent_id=agent_id,
            block_ids=before.block_ids,
            snapshot_blocks=snapshots,
            actor_user_id=principal.user_id,
            configuration_source=before.prompt_configuration_source,
            replace_existing_composition=True,
        )
        availability = {block.block_id: block.available for block in restoring_blocks}
        if availability:
            await write_session.execute(
                text("""UPDATE prompt_blocks p SET available=(v.value #>> '{}')::boolean
                FROM jsonb_each(CAST(:values AS jsonb)) v
                WHERE p.owner_agent_id=:id AND p.archived_at IS NULL AND p.name=v.key"""),
                {"id": agent_id, "values": json.dumps(availability)},
            )
        updated = await _write_settings(db, write_session, agent, before.settings, principal, restoring=True)
        stored: Any = await write_session.get(Agent, agent_id)
        metadata = dict(stored.extra_metadata or {})
        if before.system_overridden_fields is None:
            metadata.pop(SYSTEM_AGENT_OVERRIDDEN_FIELDS, None)
        else:
            metadata[SYSTEM_AGENT_OVERRIDDEN_FIELDS] = before.system_overridden_fields
        stored.extra_metadata = metadata
        row.rollback_request_id = str(request_id)
        row.rolled_back_by_user_id = principal.user_id
        row.rolled_back_at = utc_now_aware()
        row.rollback_revision = updated.revision
        await record_catalog_mutation(
            write_session,
            principal,
            action="agent.lab_rollback",
            kind="agent",
            resource_id=agent_id,
            before={"revision": agent.revision, "fingerprint": current.fingerprint},
            after={"revision": updated.revision, "restored_from_revision": row.before_revision},
        )
        await write_session.flush()
        # Check current scope/availability after replacing owned shadows; shared definitions are never restored.
        prompt_service = await get_prompt_config_service()
        _, readable = await prompt_service.preview_tenant_prompt_state(
            agent_id=agent_id,
            agent_name=agent.name,
            role=role,
            block_ids=before.block_ids,
            block_mutations=[],
            session=write_session,
        )
        prompt_block_snapshots(
            build_agent_prompt_block_catalog(
                agent_name=agent.name, owner_agent_id=agent_id, role=role, db_prompt_blocks=readable
            ),
            before.block_ids,
        )
        result = source_change_receipt(row)
    if session is None:
        await invalidate_prompt_block_caches(
            names | {block.name for block in retiring}, tenant_name=principal.tenant_name
        )
    return result


async def rollback_source_change(
    *,
    agent_id: str,
    change_id: str,
    request_id: UUID,
    expected_revision: int,
    expected_fingerprint: str,
    principal: AuthenticatedPrincipal,
) -> AgentLabSourceChangeReceipt:
    _require_actor(principal)

    async def completed():
        row = await get_source_change(agent_id, change_id, principal)
        if row is None or row.rolled_back_at is None:
            return None
        if (
            row.rollback_request_id != str(request_id)
            or expected_revision != row.after_revision
            or expected_fingerprint != row.after_fingerprint
        ):
            raise SourceChangeConflict("This source change was already rolled back")
        await invalidate_prompt_block_caches(
            set(row.before_configuration["block_ids"]) | set(row.after_configuration["block_ids"]),
            tenant_name=principal.tenant_name,
        )
        return source_change_receipt(row)

    replay = await completed()
    if replay is not None:
        return replay
    try:
        return await _rollback_source_change(
            agent_id=agent_id,
            change_id=change_id,
            request_id=request_id,
            expected_revision=expected_revision,
            expected_fingerprint=expected_fingerprint,
            principal=principal,
        )
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) != "40001":
            raise
        replay = await completed()
        if replay is not None:
            return replay
        raise SourceChangeConflict("The source changed concurrently; review it before rolling back") from exc
