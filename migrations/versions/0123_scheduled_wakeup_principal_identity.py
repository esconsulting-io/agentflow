"""Persist scheduled-wakeup principal identity and funding policy.

Revision ID: 0123_scheduled_wakeup_principal_identity
Revises: 0122_merge_goal_execution_heads
Create Date: 2026-07-10

Historical rows cannot be attributed from conversation ownership without
inventing authentication facts. They are therefore backfilled explicitly as
system-funded. New application writes default to principal funding and require
a complete signed principal snapshot.
"""

from __future__ import annotations

from base64 import urlsafe_b64decode, urlsafe_b64encode
import json
import os
from typing import Any, cast

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0123_scheduled_wakeup_principal_identity"
down_revision = "0122_merge_goal_execution_heads"
branch_labels = None
depends_on = None
backward_compatible = False

_MAPPING_ENV = "AGENTFLOW_PRINCIPAL_MIGRATION_MAP_JSON"
_DEFAULT_PROVIDER_ENV = "AGENTFLOW_LEGACY_PRINCIPAL_PROVIDER"
_DEFAULT_ISSUER_ENV = "AGENTFLOW_LEGACY_PRINCIPAL_ISSUER"
_DEFAULT_KIND_ENV = "AGENTFLOW_LEGACY_PRINCIPAL_KIND"
_KINDS = {"human", "service", "system"}
_IDENTITY_FACT_KEYS = ("provider", "issuer", "subject", "kind")

# External-system IDs such as slack_user_id and slack_user_links.auth0_user_id
# are intentionally excluded. This list contains AgentFlow principal keys only.
_PRINCIPAL_COLUMNS: tuple[tuple[str, str, str | None], ...] = (
    ("agents", "created_by_user_id", None),
    ("conversations", "owner_user_id", None),
    ("goal_runs", "created_by_user_id", None),
    ("goal_events", "actor_id", "actor_type = 'user'"),
    ("conversation_grants", "grantee_id", "grantee_type = 'user'"),
    ("conversation_grants", "granted_by_user_id", None),
    ("conversation_user_state", "user_id", None),
    ("slack_installations", "installed_by_user_id", None),
    ("slack_oauth_states", "admin_user_id", None),
    ("slack_user_links", "linked_by_user_id", None),
    ("slack_thread_bindings", "created_by_user_id", None),
    ("conversation_runs", "user_id", None),
    ("conversation_markers", "user_id", None),
    ("skills", "created_by_user_id", None),
    ("wiki_pages", "owner_user_id", None),
    ("artifacts", "created_by_user_id", None),
    ("mention_types", "created_by_user_id", None),
    ("knowledge_bases", "created_by_user_id", None),
    ("kb_documents", "uploaded_by_user_id", None),
    ("user_settings", "user_id", None),
    ("user_budget_config", "user_id", None),
    ("user_budget_config", "updated_by_user_id", None),
    ("tenant_config", "updated_by_user_id", None),
    ("prompt_configs", "user_id", None),
    ("prompt_configs", "created_by_user_id", None),
    ("prompt_blocks", "created_by_user_id", None),
    ("memories", "owner_user_id", None),
    ("mcp_credentials", "user_id", None),
    ("mcp_oauth_states", "user_id", None),
    ("tools", "created_by_user_id", None),
    ("llm_configurations", "created_by_user_id", None),
    ("llm_configurations", "updated_by_user_id", None),
    ("tenant_integrations", "created_by_user_id", None),
    ("tenant_integrations", "updated_by_user_id", None),
    ("scoped_config_overrides", "created_by_user_id", None),
    ("scoped_config_overrides", "updated_by_user_id", None),
    ("batch_jobs", "created_by_user_id", None),
    ("llm_usage_events", "user_id", None),
    ("admin_audit_logs", "actor_user_id", None),
)

_PRINCIPAL_JSONB_PATHS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("persistence_outbox", "payload", ("user_id",)),
    ("attachments", "metadata", ("uploaded_by_user_id",)),
    ("batch_jobs", "metadata", ("user_id",)),
    ("batch_jobs", "metadata", ("goal", "created_by_user_id")),
    ("goal_runs", "extra_metadata", ("created_by_user_id",)),
    ("goal_events", "payload", ("created_by_user_id",)),
    ("goal_continuations", "extra_metadata", ("created_by_user_id",)),
    ("conversation_parts", "extra_metadata", ("triggered_by_user_id",)),
)

_COLLISION_KEYS: tuple[tuple[str, str, tuple[str, ...], str | None], ...] = (
    ("user_settings", "user_id", (), None),
    ("user_budget_config", "user_id", (), None),
    ("wiki_pages", "owner_user_id", ("path",), None),
    ("conversation_user_state", "user_id", ("conversation_id",), None),
    (
        "conversation_grants",
        "grantee_id",
        ("conversation_id", "grantee_type"),
        "{alias}.grantee_type = 'user'",
    ),
    ("prompt_configs", "user_id", ("agent_id",), "{alias}.user_id IS NOT NULL"),
)


def _segment(value: str) -> str:
    return urlsafe_b64encode(value.encode("utf-8")).decode("ascii").rstrip("=")


def _canonical_id(*, provider: str, issuer: str, subject: str, kind: str) -> str:
    raw_values = {"provider": provider, "issuer": issuer, "subject": subject, "kind": kind}
    if any(not isinstance(value, str) or not value or value != value.strip() for value in raw_values.values()):
        raise RuntimeError("principal migration facts must be non-empty exact strings")
    normalized_issuer = issuer.rstrip("/")
    if not normalized_issuer:
        raise RuntimeError("principal migration issuer must contain a non-empty value after normalization")
    values = {**raw_values, "issuer": normalized_issuer}
    if kind not in _KINDS:
        raise RuntimeError(f"principal migration kind must be one of {sorted(_KINDS)}")
    return f"afp:v1:{kind}:{_segment(provider)}:{_segment(values['issuer'])}:{_segment(subject)}"


def _validate_canonical_id(value: str) -> None:
    parts = value.split(":")
    if len(parts) != 6 or parts[:2] != ["afp", "v1"] or parts[2] not in _KINDS:
        raise RuntimeError(f"malformed canonical principal ID found in persisted state: {value!r}")
    try:
        decoded = [urlsafe_b64decode(part + "=" * (-len(part) % 4)).decode("utf-8") for part in parts[3:]]
    except (UnicodeDecodeError, ValueError) as exc:
        raise RuntimeError(f"malformed canonical principal ID found in persisted state: {value!r}") from exc
    if _canonical_id(provider=decoded[0], issuer=decoded[1], subject=decoded[2], kind=parts[2]) != value:
        raise RuntimeError(f"non-canonical principal ID found in persisted state: {value!r}")


def _mapping_config() -> tuple[dict[str, dict[str, str]], dict[str, str] | None]:
    raw_mapping = os.environ.get(_MAPPING_ENV)
    default_values = {
        "provider": os.environ.get(_DEFAULT_PROVIDER_ENV),
        "issuer": os.environ.get(_DEFAULT_ISSUER_ENV),
        "kind": os.environ.get(_DEFAULT_KIND_ENV),
    }
    configured = [value is not None for value in default_values.values()]
    if raw_mapping is not None and any(configured):
        raise RuntimeError(
            f"{_MAPPING_ENV} cannot be combined with {_DEFAULT_PROVIDER_ENV}, "
            f"{_DEFAULT_ISSUER_ENV}, or {_DEFAULT_KIND_ENV}"
        )
    if any(configured) and not all(configured):
        raise RuntimeError(
            f"{_DEFAULT_PROVIDER_ENV}, {_DEFAULT_ISSUER_ENV}, and {_DEFAULT_KIND_ENV} must be configured together"
        )

    mapping: dict[str, dict[str, str]] = {}
    if raw_mapping is not None:
        try:
            parsed = json.loads(raw_mapping)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"{_MAPPING_ENV} must be a valid JSON object") from exc
        if not isinstance(parsed, dict):
            raise RuntimeError(f"{_MAPPING_ENV} must be a JSON object")
        for legacy_id, facts in parsed.items():
            if (
                not isinstance(legacy_id, str)
                or not legacy_id
                or legacy_id != legacy_id.strip()
                or not isinstance(facts, dict)
            ):
                raise RuntimeError(f"{_MAPPING_ENV} entries must map exact legacy IDs to identity objects")
            if set(facts) != set(_IDENTITY_FACT_KEYS):
                raise RuntimeError(f"{_MAPPING_ENV} identity objects must contain exactly {_IDENTITY_FACT_KEYS}")
            validated_facts = {key: facts[key] for key in _IDENTITY_FACT_KEYS}
            _canonical_id(**validated_facts)
            mapping[legacy_id] = validated_facts

    default = cast(dict[str, str], default_values) if all(configured) else None
    if default is not None:
        _canonical_id(subject="legacy-principal", **default)
    return mapping, default


def _table_columns(bind: Any) -> dict[str, set[str]]:
    inspector = sa.inspect(bind)
    return {table: {column["name"] for column in inspector.get_columns(table)} for table in inspector.get_table_names()}


def _where(predicate: str | None) -> str:
    return f" AND ({predicate})" if predicate else ""


def _legacy_ids(bind: Any, available: dict[str, set[str]]) -> set[str]:
    values: set[str] = set()
    for table, column, predicate in _PRINCIPAL_COLUMNS:
        if column not in available.get(table, set()):
            continue
        rows = bind.execute(
            sa.text(f'SELECT DISTINCT "{column}" FROM "{table}" WHERE "{column}" IS NOT NULL{_where(predicate)}')
        ).scalars()
        values.update(str(value) for value in rows)
    for table, column, path in _PRINCIPAL_JSONB_PATHS:
        if column not in available.get(table, set()):
            continue
        path_literal = "{" + ",".join(path) + "}"
        rows = bind.execute(
            sa.text(
                f'SELECT DISTINCT "{column}" #>> \'{path_literal}\' FROM "{table}" '
                f"WHERE \"{column}\" #>> '{path_literal}' IS NOT NULL"
            )
        ).scalars()
        values.update(str(value) for value in rows)
    return values


def _resolved_mapping(legacy_ids: set[str]) -> dict[str, str]:
    explicit, default = _mapping_config()
    resolved: dict[str, str] = {}
    for legacy_id in sorted(legacy_ids):
        if legacy_id.startswith("afp:"):
            _validate_canonical_id(legacy_id)
            continue
        facts = explicit.get(legacy_id)
        if facts is None and default is not None:
            facts = {**default, "subject": legacy_id}
        if facts is None:
            raise RuntimeError(
                f"legacy principal ID {legacy_id!r} has no verified migration mapping; "
                f"configure {_MAPPING_ENV} or the explicit legacy provider/issuer/kind tuple"
            )
        canonical = _canonical_id(**facts)
        if canonical in resolved.values():
            raise RuntimeError(f"multiple legacy principal IDs map to canonical target {canonical!r}")
        resolved[legacy_id] = canonical
    return resolved


def _assert_no_collisions(
    bind: Any,
    available: dict[str, set[str]],
    mapping: dict[str, str],
) -> None:
    for table, column, companion_columns, predicate_template in _COLLISION_KEYS:
        if not {column, *companion_columns} <= available.get(table, set()):
            continue
        companion_match = "".join(
            f' AND legacy."{key}" IS NOT DISTINCT FROM target."{key}"' for key in companion_columns
        )
        predicates = ""
        if predicate_template:
            predicates = (
                f" AND ({predicate_template.format(alias='legacy')}) AND ({predicate_template.format(alias='target')})"
            )
        for legacy_id, canonical_id in mapping.items():
            collision = bind.execute(
                sa.text(
                    f'SELECT 1 FROM "{table}" legacy JOIN "{table}" target ON '
                    f'legacy."{column}" = :legacy_id AND target."{column}" = :canonical_id'
                    f"{companion_match}{predicates} LIMIT 1"
                ),
                {"legacy_id": legacy_id, "canonical_id": canonical_id},
            ).first()
            if collision is not None:
                raise RuntimeError(
                    f"principal migration collision in {table}.{column}: target {canonical_id!r} already exists"
                )


def _migrate_principal_ids(bind: Any) -> None:
    available = _table_columns(bind)
    mapping = _resolved_mapping(_legacy_ids(bind, available))
    if not mapping:
        return
    _assert_no_collisions(bind, available, mapping)

    for legacy_id, canonical_id in mapping.items():
        for table, column, predicate in _PRINCIPAL_COLUMNS:
            if column not in available.get(table, set()):
                continue
            bind.execute(
                sa.text(
                    f'UPDATE "{table}" SET "{column}" = :canonical_id WHERE "{column}" = :legacy_id{_where(predicate)}'
                ),
                {"legacy_id": legacy_id, "canonical_id": canonical_id},
            )
        for table, column, path in _PRINCIPAL_JSONB_PATHS:
            if column not in available.get(table, set()):
                continue
            path_literal = "{" + ",".join(path) + "}"
            bind.execute(
                sa.text(
                    f'UPDATE "{table}" SET "{column}" = jsonb_set('
                    f"\"{column}\", '{path_literal}', to_jsonb(CAST(:canonical_id AS text)), false) "
                    f"WHERE \"{column}\" #>> '{path_literal}' = :legacy_id"
                ),
                {"legacy_id": legacy_id, "canonical_id": canonical_id},
            )


def upgrade() -> None:
    _migrate_principal_ids(op.get_bind())
    op.add_column(
        "scheduled_wakeups",
        sa.Column("funding_policy", sa.String(length=16), nullable=False, server_default="system"),
    )
    op.add_column(
        "scheduled_wakeups",
        sa.Column("principal_snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.create_check_constraint(
        "ck_scheduled_wakeups_funding_principal",
        "scheduled_wakeups",
        "(funding_policy = 'system' AND principal_snapshot IS NULL) OR "
        "(funding_policy = 'principal' AND principal_snapshot IS NOT NULL)",
    )
    # Keep this default for rolling deploys: old application writers omit both
    # new columns and must continue creating explicitly system-funded wakeups.


def downgrade() -> None:
    raise RuntimeError(
        "0123_scheduled_wakeup_principal_identity is irreversible: principal IDs were migrated without a reversible map"
    )
