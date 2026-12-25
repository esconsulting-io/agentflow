"""The tenant guardrail catalog: settings, workspace guardrails and agent instances.

Each tenant's ``guardrails`` table holds one row per built-in (converged from the code-declared definitions at
bootstrap) and per workspace guardrail a tenant admin created (``custom_<hex>`` slugs). An agent holds a guardrail
through an ``agent_guardrails`` instance: a snapshot of the catalog's editable settings, taken when the guardrail is
assigned and then edited per agent. Agents receive guardrails only by explicit assignment.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, NotRequired, TypedDict, cast
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.catalog.guardrail_assignments import GuardrailAssignmentStore
from agentflow_core.database.agent_assignment_store import AgentAssignmentStore, GuardrailInstanceRow
from agentflow_core.database.connection import get_database, require_current_tenant
from agentflow_core.guardrails.catalog_store import GuardrailCatalogStore
from agentflow_core.guardrails.config import validate_guardrail_config
from agentflow_core.guardrails.constants import GUARDRAIL_POLICY_NATIVE_MODELS
from agentflow_core.guardrails.definition import (
    GuardrailCadence,
    GuardrailDefinition,
    GuardrailEvaluatorType,
    GuardrailExecutionMode,
    GuardrailStage,
    GuardrailViolationAction,
    empty_guardrail_config_schema,
    is_custom_guardrail_slug,
)
from agentflow_core.guardrails.definitions import get_guardrail_definition, load_guardrail_definitions
from agentflow_core.guardrails.model_probe import probe_guardrail_model
from agentflow_core.guardrails.validation import (
    GuardrailInvalidError,
    validate_guardrail_cadence,
    validate_guardrail_check_every_n_messages,
    validate_guardrail_model_id,
    validate_guardrail_on_violation,
    validate_guardrail_on_violation_for_stage,
    validate_guardrail_policy,
    validate_guardrail_replacement_message,
)
from agentflow_core.llm.tenant_model_policy import TenantModelPolicy
from agentflow_core.llm.tenant_resolution import chat_model_waterfall, get_available_guardrail_model_ids
from agentflow_core.llm.tenant_resolver import tenant_model_resolver as get_tenant_llm_service
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.resource_draft_creation import DraftCreation
from agentflow_core.utils.db_session import write_scope
from agentflow_core.utils.json_types import JsonObject

logger = get_logger()


class GuardrailNotFoundError(LookupError):
    """No active catalog guardrail has this slug."""


class GuardrailUnavailableError(Exception):
    """The guardrail cannot be used for the requested catalog mutation or new assignment."""


class GuardrailBuiltInError(Exception):
    """Built-in guardrails are code-owned and cannot be deleted."""


class GuardrailDeleteForbiddenError(Exception):
    """Only a tenant admin or the guardrail's creator may delete a workspace guardrail."""


class GuardrailSetting(TypedDict):
    """A catalog row as the tenant sees it: effective settings, shipped defaults and the editor contract."""

    id: str
    source: str
    label: str
    description: str
    stage: GuardrailStage
    execution_mode: GuardrailExecutionMode
    evaluator_type: GuardrailEvaluatorType
    policy: str | None
    default_policy: str | None
    replacement_message: str
    default_replacement_message: str
    model: str | None
    default_model: str | None
    # Extension-owned JSON objects: each guardrail's config_schema decides their keys.
    config: JsonObject
    default_config: JsonObject
    config_schema: JsonObject
    cadence: GuardrailCadence
    default_cadence: GuardrailCadence
    check_every_n_messages: int
    default_check_every_n_messages: int
    on_violation: GuardrailViolationAction
    default_on_violation: GuardrailViolationAction
    available: bool
    customized: bool
    created_by_user_id: str | None
    created_at: object
    updated_at: object
    catalog_unavailable_reason: NotRequired[Literal["not_initialized", "no_evaluator_model"] | None]


class GuardrailEditorSetting(GuardrailSetting):
    """A setting with the models the tenant may choose for it."""

    available_models: list[str]


class GuardrailInstance(TypedDict):
    """An agent's instance settings, and whether they differ from its catalog row's shipped defaults."""

    instance_id: str
    policy: str | None
    replacement_message: str
    model: str | None
    config: dict[str, object]
    cadence: GuardrailCadence
    check_every_n_messages: int
    on_violation: GuardrailViolationAction
    customized: bool


@dataclass(frozen=True, slots=True)
class GuardrailInstanceSettings:
    """The editable settings of one agent-owned guardrail instance."""

    policy: str | None
    replacement_message: str
    model: str | None
    config: dict[str, object]
    cadence: GuardrailCadence
    check_every_n_messages: int
    on_violation: GuardrailViolationAction


def guardrail_definition(slug: str) -> GuardrailDefinition | None:
    """The built-in definition for ``slug``; ``None`` for a workspace guardrail slug.

    Raises :class:`GuardrailNotFoundError` for any other slug.
    """
    if is_custom_guardrail_slug(slug):
        return None
    definition = get_guardrail_definition(slug)
    if definition is None:
        raise GuardrailNotFoundError(f"Guardrail '{slug}' not found")
    return definition


def default_guardrail_model(model_policy: TenantModelPolicy, declared_model: str | None) -> str | None:
    """The model an LLM guardrail starts with for this tenant, or ``None`` when no tenant model can evaluate it.

    The declared model when the tenant can run it; otherwise the first strict-schema model of the tenant model
    waterfall that is not policy-native (a policy-native model reads only its own policy format).
    """
    if declared_model in get_available_guardrail_model_ids(model_policy):
        return declared_model
    return next(
        (
            model
            for model in chat_model_waterfall(model_policy, (), require_json_schema=True)
            if model not in GUARDRAIL_POLICY_NATIVE_MODELS
        ),
        None,
    )


def _require_tenant() -> str:
    return require_current_tenant("Tenant context is required for guardrail settings")


async def _available_guardrail_models(tenant: str) -> tuple[str, ...]:
    policy = await get_tenant_llm_service().get_model_policy(tenant)
    return tuple(sorted(get_available_guardrail_model_ids(policy)))


def _validate_available_model(value: object, available_models: tuple[str, ...]) -> str:
    model = validate_guardrail_model_id(value)
    if model not in available_models:
        raise GuardrailInvalidError(f"model must be one of: {', '.join(available_models)}")
    return model


async def _validated_evaluator_settings(
    *, policy: object, model: object, tenant: str
) -> tuple[str, str, tuple[str, ...]]:
    """Validate a guardrail's policy and its model against the tenant's models.

    Returns the policy, the model and the tenant's guardrail models.
    """
    available_models = await _available_guardrail_models(tenant)
    return validate_guardrail_policy(policy), _validate_available_model(model, available_models), available_models


def _submitted_config(definition: GuardrailDefinition | None, value: object) -> dict[str, object]:
    """A submitted config checked against the guardrail's config schema."""
    try:
        return validate_guardrail_config(definition, value)
    except ValueError as exc:
        raise GuardrailInvalidError(str(exc)) from exc


async def _probe_submitted_model(
    *, guardrail_id: str, model: str, tenant: str, policy: str, custom_stage: GuardrailStage | None
) -> None:
    """Probe a submitted model with its policy; a model that fails the probe is an invalid setting."""
    try:
        await probe_guardrail_model(
            guardrail_id=guardrail_id, model=model, tenant=tenant, policy=policy, custom_stage=custom_stage
        )
    except ValueError as exc:
        raise GuardrailInvalidError(str(exc)) from exc


def _setting_payload(row: dict[str, object]) -> GuardrailSetting:
    slug = cast(str, row["slug"])
    definition = guardrail_definition(slug)
    return GuardrailSetting(
        id=slug,
        source="custom" if definition is None else "system",
        label=cast(str, row["label"]),
        description=cast(str, row["description"]),
        stage=cast(GuardrailStage, row["stage"]),
        execution_mode=cast(GuardrailExecutionMode, row["execution_mode"]),
        evaluator_type=cast(GuardrailEvaluatorType, row["evaluator_type"]),
        policy=cast(str | None, row["policy"]),
        default_policy=cast(str | None, row["default_policy"]),
        replacement_message=cast(str, row["replacement_message"]),
        default_replacement_message=cast(str, row["default_replacement_message"]),
        model=cast(str | None, row["model"]),
        default_model=cast(str | None, row["default_model"]),
        config=validate_guardrail_config(definition, row["config"]),
        default_config=validate_guardrail_config(definition, row["default_config"]),
        config_schema=definition.config_schema if definition else empty_guardrail_config_schema(),
        cadence=validate_guardrail_cadence(row["cadence"]),
        default_cadence=validate_guardrail_cadence(row["default_cadence"]),
        check_every_n_messages=validate_guardrail_check_every_n_messages(row["check_every_n_messages"]),
        default_check_every_n_messages=validate_guardrail_check_every_n_messages(row["default_check_every_n_messages"]),
        on_violation=validate_guardrail_on_violation(row["on_violation"]),
        default_on_violation=validate_guardrail_on_violation(row["default_on_violation"]),
        available=cast(bool, row["available"]),
        customized=cast(bool, row["customized"]),
        created_by_user_id=cast(str | None, row["created_by_user_id"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        catalog_unavailable_reason=None,
    )


def _uninitialized_setting(definition: GuardrailDefinition) -> GuardrailSetting:
    """Project a known built-in without inventing a persisted evaluator or changing assignments."""
    return GuardrailSetting(
        id=definition.slug,
        source="system",
        label=definition.label,
        description=definition.description,
        stage=definition.stage,
        execution_mode=definition.execution_mode,
        evaluator_type=definition.evaluator_type,
        policy=definition.default_policy,
        default_policy=definition.default_policy,
        replacement_message=definition.default_replacement_message,
        default_replacement_message=definition.default_replacement_message,
        model=None,
        default_model=None,
        config=dict(definition.default_config),
        default_config=dict(definition.default_config),
        config_schema=definition.config_schema,
        cadence=definition.cadence,
        default_cadence=definition.cadence,
        check_every_n_messages=definition.default_check_every_n_messages,
        default_check_every_n_messages=definition.default_check_every_n_messages,
        on_violation=definition.default_on_violation,
        default_on_violation=definition.default_on_violation,
        available=False,
        customized=False,
        created_by_user_id=None,
        created_at=None,
        updated_at=None,
        catalog_unavailable_reason="not_initialized",
    )


def _editor_setting(row: dict[str, object], available_models: tuple[str, ...]) -> GuardrailEditorSetting:
    setting = _setting_payload(row)
    return GuardrailEditorSetting(
        **setting,
        available_models=list(available_models),
    )


def agent_guardrail_instance_payload(row: GuardrailInstanceRow, setting: GuardrailSetting) -> GuardrailInstance:
    """An agent instance's settings, ``customized`` when any differs from its catalog row's shipped defaults."""
    definition = guardrail_definition(setting["id"])
    config = validate_guardrail_config(definition, row["config"])
    cadence = validate_guardrail_cadence(row["cadence"])
    check_every_n_messages = validate_guardrail_check_every_n_messages(row["check_every_n_messages"])
    action = validate_guardrail_on_violation(row["on_violation"])
    return GuardrailInstance(
        instance_id=str(row["instance_id"]),
        policy=cast(str | None, row["policy"]),
        replacement_message=cast(str, row["replacement_message"]),
        model=cast(str | None, row["model"]),
        config=config,
        cadence=cadence,
        check_every_n_messages=check_every_n_messages,
        on_violation=action,
        customized=(
            row["policy"] != setting["default_policy"]
            or row["model"] != setting["default_model"]
            or row["replacement_message"] != setting["default_replacement_message"]
            or config != setting["default_config"]
            or cadence != setting["default_cadence"]
            or check_every_n_messages != setting["default_check_every_n_messages"]
            or action != setting["default_on_violation"]
        ),
    )


async def require_guardrail_catalog_row(guardrail_id: str, *, session: AsyncSession | None = None) -> dict[str, object]:
    """Require a persisted row; known built-ins awaiting initialization are unavailable."""
    definition = guardrail_definition(guardrail_id)
    row = await GuardrailCatalogStore(await get_database()).get_db_guardrail(guardrail_id, session=session)
    if row is None:
        if definition is not None:
            raise GuardrailUnavailableError(f"Guardrail '{guardrail_id}' requires catalog initialization")
        raise GuardrailNotFoundError(f"Guardrail '{guardrail_id}' not found")
    return row


async def get_guardrail_settings(*, session: AsyncSession | None = None) -> list[GuardrailSetting]:
    """Every active guardrail's tenant settings: built-ins in code-declared order, then workspace guardrails."""
    rows = await GuardrailCatalogStore(await get_database()).list_active_db_guardrails(session=session)
    rows_by_slug: dict[str, dict[str, object]] = {}
    for row in rows:
        slug = cast(str, row["slug"])
        if slug in rows_by_slug:
            raise ValueError(f"Duplicate guardrail catalog row: {slug!r}")
        rows_by_slug[slug] = row
    built_in = {definition.slug: definition for definition in load_guardrail_definitions()}
    workspace = [slug for slug in rows_by_slug if is_custom_guardrail_slug(slug)]
    unknown = rows_by_slug.keys() - set(built_in) - set(workspace)
    if unknown:
        raise RuntimeError(f"Unknown guardrail catalog rows: {sorted(unknown)}")
    return [
        _setting_payload(rows_by_slug[slug]) if slug in rows_by_slug else _uninitialized_setting(built_in[slug])
        for slug in (*built_in, *workspace)
    ]


async def get_guardrail_setting(guardrail_id: str) -> GuardrailEditorSetting:
    """One guardrail's settings with the tenant's model choices."""
    definition = guardrail_definition(guardrail_id)
    row = await GuardrailCatalogStore(await get_database()).get_db_guardrail(guardrail_id)
    if row is None and definition is None:
        raise GuardrailNotFoundError(f"Guardrail '{guardrail_id}' not found")
    models = await _available_guardrail_models(_require_tenant())
    if row is not None:
        return _editor_setting(row, models)
    assert definition is not None
    setting = _uninitialized_setting(definition)
    if not models:
        setting["catalog_unavailable_reason"] = "no_evaluator_model"
    return GuardrailEditorSetting(**setting, available_models=list(models))


async def list_guardrail_models() -> tuple[str, ...]:
    """The models the tenant may choose for an LLM guardrail."""
    return await _available_guardrail_models(_require_tenant())


async def create_guardrail(
    *,
    name: str,
    description: str,
    stage: GuardrailStage,
    execution_mode: GuardrailExecutionMode,
    policy: str,
    model: str,
    replacement_message: str,
    cadence: GuardrailCadence,
    check_every_n_messages: int,
    on_violation: GuardrailViolationAction,
    created_by: str,
    draft_creation: DraftCreation | None = None,
    session: AsyncSession | None = None,
) -> GuardrailEditorSetting:
    """Create a workspace LLM guardrail; its initial settings are its shipped defaults.

    A caller that passes ``session`` joins its open transaction and owns the commit.
    """
    tenant = _require_tenant()
    models = await _available_guardrail_models(tenant)
    cleaned_policy = validate_guardrail_policy(policy)
    cleaned_model = _validate_available_model(model, models)
    cleaned_message = validate_guardrail_replacement_message(replacement_message)
    cleaned_cadence = validate_guardrail_cadence(cadence)
    cleaned_count = validate_guardrail_check_every_n_messages(check_every_n_messages)
    cleaned_action = validate_guardrail_on_violation_for_stage(validate_guardrail_on_violation(on_violation), stage)
    slug = f"custom_{uuid4().hex}"
    await _probe_submitted_model(
        guardrail_id=slug, model=cleaned_model, tenant=tenant, policy=cleaned_policy, custom_stage=stage
    )
    db = await get_database()
    async with write_scope(db, session) as scoped:
        if draft_creation is not None:
            await draft_creation.lock(scoped)
        row = await GuardrailCatalogStore(db).insert_db_guardrail_in_session(
            scoped,
            slug=slug,
            label=name,
            description=description,
            stage=stage,
            execution_mode=execution_mode,
            policy=cleaned_policy,
            model=cleaned_model,
            replacement_message=cleaned_message,
            cadence=cleaned_cadence,
            check_every_n_messages=cleaned_count,
            on_violation=cleaned_action,
            created_by=created_by,
        )
        if draft_creation is not None:
            await draft_creation.finish(scoped, slug)
    logger.info(
        f"Workspace guardrail created: guardrail_id={slug} by={created_by}",
        event="guardrails.created",
        data={"guardrail_id": slug, "created_by": created_by},
    )
    return _editor_setting(row, models)


async def set_guardrail_setting(
    guardrail_id: str,
    *,
    policy: str | None,
    replacement_message: str,
    model: str | None,
    config: dict[str, object],
    cadence: GuardrailCadence,
    check_every_n_messages: int,
    on_violation: GuardrailViolationAction,
    available: bool | None,
    updated_by: str,
    session: AsyncSession | None = None,
) -> GuardrailEditorSetting:
    """Write one guardrail's tenant settings and return them.

    ``available`` keeps its stored value when ``None``; it gates new assignments and whether assigned instances run.
    A changed LLM policy or model is probed before anything is written. A caller that passes ``session`` joins its
    open transaction and owns the commit.
    """
    tenant = _require_tenant()
    current = await require_guardrail_catalog_row(guardrail_id)
    definition = guardrail_definition(guardrail_id)
    cleaned_policy, cleaned_model, models = await _validated_evaluator_settings(
        policy=policy, model=model, tenant=tenant
    )
    stage = cast(GuardrailStage, current["stage"])
    cleaned_config = _submitted_config(definition, config)
    cleaned_message = validate_guardrail_replacement_message(replacement_message)
    cleaned_cadence = validate_guardrail_cadence(cadence)
    cleaned_count = validate_guardrail_check_every_n_messages(check_every_n_messages)
    cleaned_action = validate_guardrail_on_violation_for_stage(validate_guardrail_on_violation(on_violation), stage)
    if available is not None and not isinstance(available, bool):
        raise GuardrailInvalidError("available must be a boolean or null")
    if current["model"] != cleaned_model or current["policy"] != cleaned_policy:
        await _probe_submitted_model(
            guardrail_id=guardrail_id,
            model=cleaned_model,
            tenant=tenant,
            policy=cleaned_policy,
            custom_stage=stage if definition is None else None,
        )
    db = await get_database()
    async with write_scope(db, session) as scoped:
        row = await GuardrailCatalogStore(db).update_db_guardrail_settings_in_session(
            scoped,
            guardrail_id,
            policy=cleaned_policy,
            model=cleaned_model,
            replacement_message=cleaned_message,
            config=cleaned_config,
            cadence=cleaned_cadence,
            check_every_n_messages=cleaned_count,
            on_violation=cleaned_action,
            available=cast(bool, current["available"]) if available is None else available,  # untyped catalog row
            updated_by=updated_by,
        )
        if row is None:
            raise GuardrailNotFoundError(f"Guardrail '{guardrail_id}' not found")
    logger.info(
        f"Tenant guardrail setting updated: guardrail_id={guardrail_id} customized={row['customized']} by={updated_by}",
        event="tenant_config.guardrails.updated",
        data={"guardrail_id": guardrail_id, "customized": row["customized"], "updated_by": updated_by},
    )
    return _editor_setting(row, models)


def guardrail_delete_authorized(created_by_user_id: str | None, *, user_id: str, is_tenant_admin: bool) -> bool:
    """Whether a caller may delete a guardrail: a tenant admin, or the user who created it."""
    return is_tenant_admin or created_by_user_id == user_id


async def delete_guardrail(
    guardrail_id: str, *, deleted_by: str, is_tenant_admin: bool, session: AsyncSession | None = None
) -> None:
    """Archive a workspace guardrail and deactivate every agent instance of it, in one transaction.

    Checks run in the API order: an unknown slug raises :class:`GuardrailNotFoundError`, a caller who is neither a
    tenant admin nor the guardrail's creator raises :class:`GuardrailDeleteForbiddenError`, and a built-in raises
    :class:`GuardrailBuiltInError`. A caller that passes ``session`` joins its open transaction and owns the
    commit.
    """
    definition = guardrail_definition(guardrail_id)
    db = await get_database()
    async with write_scope(db, session) as scoped:
        # The row lock makes a concurrent assignment wait, then see the archived row and write nothing.
        row = await GuardrailCatalogStore(db).get_db_guardrail(guardrail_id, session=scoped, for_update=True)
        if row is None:
            raise GuardrailNotFoundError(f"Guardrail '{guardrail_id}' not found")
        if not guardrail_delete_authorized(
            cast(str | None, row["created_by_user_id"]), user_id=deleted_by, is_tenant_admin=is_tenant_admin
        ):
            raise GuardrailDeleteForbiddenError(
                f"Only a tenant admin or the guardrail's creator may delete guardrail '{guardrail_id}'."
            )
        if definition is not None:
            raise GuardrailBuiltInError(f"Guardrail '{guardrail_id}' is built in and cannot be deleted.")
        deactivated = await GuardrailCatalogStore(db).archive_db_guardrail_in_session(
            scoped, guardrail_id, archived_by=deleted_by
        )
    logger.info(
        f"Workspace guardrail deleted: guardrail_id={guardrail_id} instances={deactivated} by={deleted_by}",
        event="guardrails.deleted",
        data={"guardrail_id": guardrail_id, "deactivated_instances": deactivated, "deleted_by": deleted_by},
    )


@dataclass(frozen=True, slots=True)
class PreparedGuardrailAssignment:
    """One guardrail assignment, its settings validated and a changed model or policy probed, ready to write."""

    slug: str
    catalog_id: str
    settings: GuardrailInstanceSettings | None


async def prepare_agent_guardrail(
    agent_id: str, guardrail_id: str, *, settings: GuardrailInstanceSettings | None
) -> PreparedGuardrailAssignment:
    """Validate assigning ``guardrail_id`` to ``agent_id`` with ``settings`` before any transaction opens.

    The guardrail must be available unless the agent already holds it. ``settings`` are validated, and an LLM model
    or policy that differs from the agent's instance, or from the catalog for a guardrail it lacks, is probed.
    """
    catalog = await require_guardrail_catalog_row(guardrail_id)
    definition = guardrail_definition(guardrail_id)
    current = await AgentAssignmentStore(await get_database()).get_agent_guardrail_instance(agent_id, guardrail_id)
    if current is None and not catalog["available"]:
        raise GuardrailUnavailableError(f"Guardrail '{guardrail_id}' is unavailable and cannot be assigned.")
    if settings is None:
        return PreparedGuardrailAssignment(guardrail_id, cast(str, catalog["id"]), None)
    tenant = _require_tenant()
    cleaned_policy, cleaned_model, _models = await _validated_evaluator_settings(
        policy=settings.policy, model=settings.model, tenant=tenant
    )
    stage = cast(GuardrailStage, catalog["stage"])
    cleaned = GuardrailInstanceSettings(
        policy=cleaned_policy,
        replacement_message=validate_guardrail_replacement_message(settings.replacement_message),
        model=cleaned_model,
        config=_submitted_config(definition, settings.config),
        cadence=validate_guardrail_cadence(settings.cadence),
        check_every_n_messages=validate_guardrail_check_every_n_messages(settings.check_every_n_messages),
        on_violation=validate_guardrail_on_violation_for_stage(
            validate_guardrail_on_violation(settings.on_violation), stage
        ),
    )
    snapshot = catalog if current is None else current
    if snapshot["model"] != cleaned_model or snapshot["policy"] != cleaned_policy:
        await _probe_submitted_model(
            guardrail_id=guardrail_id,
            model=cleaned_model,
            tenant=tenant,
            policy=cleaned_policy,
            custom_stage=stage if definition is None else None,
        )
    return PreparedGuardrailAssignment(guardrail_id, cast(str, catalog["id"]), cleaned)


async def write_agent_guardrail(
    session: AsyncSession, agent_id: str, prepared: PreparedGuardrailAssignment, *, updated_by: str
) -> None:
    """Assign a prepared guardrail (idempotent) and write its settings in the caller's transaction.

    Assigning a guardrail the agent does not hold snapshots the current catalog settings into an agent-owned
    instance; later catalog edits never rewrite it.
    """
    db = await get_database()
    if not await GuardrailAssignmentStore(db).assign_guardrail_in_session(
        session, agent_id, prepared.catalog_id, assigned_by=updated_by
    ):
        raise GuardrailUnavailableError(f"Guardrail '{prepared.slug}' is unavailable and cannot be assigned.")
    cleaned = prepared.settings
    if cleaned is not None:
        updated = await GuardrailAssignmentStore(db).update_agent_guardrail_instance_in_session(
            session,
            agent_id,
            prepared.slug,
            policy=cleaned.policy,
            model=cleaned.model,
            config=cleaned.config,
            replacement_message=cleaned.replacement_message,
            cadence=cleaned.cadence,
            check_every_n_messages=cleaned.check_every_n_messages,
            on_violation=cleaned.on_violation,
            updated_by=updated_by,
        )
        if updated is None:
            raise RuntimeError(f"Guardrail '{prepared.slug}' instance for agent '{agent_id}' was not written")
    logger.info(
        f"Agent guardrail assigned: agent_id={agent_id} guardrail_id={prepared.slug} by={updated_by}",
        event="agent_config.guardrails.instance_updated",
        data={"agent_id": agent_id, "guardrail_id": prepared.slug, "updated_by": updated_by},
    )


async def assign_agent_guardrail(
    agent_id: str, guardrail_id: str, *, settings: GuardrailInstanceSettings | None, updated_by: str
) -> None:
    """Assign a guardrail to an agent (idempotent) and, when ``settings`` are given, set the instance's settings.

    See ``prepare_agent_guardrail`` for the checks made before the assignment and settings commit together.
    """
    prepared = await prepare_agent_guardrail(agent_id, guardrail_id, settings=settings)
    db = await get_database()
    async with write_scope(db, None) as session:
        await write_agent_guardrail(session, agent_id, prepared, updated_by=updated_by)
