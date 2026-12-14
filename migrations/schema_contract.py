"""Schema ownership and Alembic autogenerate safety contracts.

SQLAlchemy metadata is authoritative whenever it declares an object.  The
registry below only protects reflected-only objects whose DDL is intentionally
owned by a migration or by PostgreSQL.  Adding a model for a registered object
therefore transfers comparison back to Alembic automatically.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from decimal import Decimal
from functools import cache
import json
import os
from pathlib import Path
import re
from typing import Literal

from alembic import util
from alembic.autogenerate.api import AutogenContext
from alembic.config import Config
from alembic.operations import ops
from alembic.runtime.plugins import Plugin
import sqlalchemy as sa
from sqlalchemy.engine import Connection
from sqlalchemy.schema import MetaData, SchemaItem

SchemaObjectKind = Literal["table", "column", "index"]
SchemaObjectOwner = Literal["migration", "postgresql", "retired"]

_IDENTIFIER_RE = re.compile(r"^[a-z_][a-z0-9_]*$")


@dataclass(frozen=True, order=True)
class ExternallyOwnedObject:
    """A reflected schema object that Alembic metadata does not fully own."""

    kind: SchemaObjectKind
    table_name: str
    name: str
    owner: SchemaObjectOwner
    reason: str
    expected_type: str | None = None
    expected_generated_expression: str | None = None

    @property
    def key(self) -> tuple[SchemaObjectKind, str, str]:
        return (self.kind, self.table_name, self.name)


def _migration_table(name: str, reason: str) -> ExternallyOwnedObject:
    return ExternallyOwnedObject("table", name, name, "migration", reason)


def _migration_index(table_name: str, name: str, reason: str) -> ExternallyOwnedObject:
    return ExternallyOwnedObject("index", table_name, name, "migration", reason)


def _migration_column(
    table_name: str,
    name: str,
    reason: str,
    *,
    expected_type: str | None = None,
    expected_generated_expression: str | None = None,
) -> ExternallyOwnedObject:
    return ExternallyOwnedObject(
        "column",
        table_name,
        name,
        "migration",
        reason,
        expected_type,
        expected_generated_expression,
    )


def _retired_column(table_name: str, name: str, reason: str, *, expected_type: str) -> ExternallyOwnedObject:
    """A column the schema keeps for the previous release while metadata deliberately no longer maps it."""
    return ExternallyOwnedObject("column", table_name, name, "retired", reason, expected_type)


def _retired_index(table_name: str, name: str, reason: str) -> ExternallyOwnedObject:
    """An index on a retired column, dropped with it."""
    return ExternallyOwnedObject("index", table_name, name, "retired", reason)


# Expand/contract step 2: the application stopped mapping these legacy lifecycle columns, but the previous stable
# release still selects them, so triggers keep them current until the contract migration drops them.
_LEGACY_LIFECYCLE = "unmapped lifecycle column kept for the previous release until the ES-1022 drop"
_TIMESTAMPTZ = "timestamp with time zone"

# These tables deliberately began as raw-SQL or migration-local persistence
# surfaces.  A later ORM mapping takes precedence automatically because the
# include hook only filters reflected-only objects.
EXTERNALLY_OWNED_OBJECTS: tuple[ExternallyOwnedObject, ...] = (
    _migration_table("admin_audit_events", "append-only audit storage is migration-defined"),
    _migration_table("agent_lab_trace_phase_blobs", "content-addressed trace blobs are raw-SQL storage"),
    _migration_table("agent_lab_trace_phase_payloads", "trace payload links are raw-SQL storage"),
    _migration_table("batch_job_items", "batch worker storage is migration-defined"),
    _migration_table("batch_jobs", "batch worker storage is migration-defined"),
    _migration_table("brand_profile", "singleton brand data was introduced and evolved by migrations"),
    _migration_table("budget_funding_provider", "withdrawn-extension funding fence uses explicit SQL"),
    _migration_table("cached_results", "tool-result cache storage is migration-defined"),
    _migration_table("funder_authorities", "generation-fenced funder recovery uses explicit SQL"),
    _migration_table("funder_attempt_bindings", "immutable admission enrollment uses explicit SQL"),
    _migration_table("funder_delivery_events", "transactional budget delivery intents use explicit SQL"),
    _migration_table("funder_enrollment_requests", "trusted scoped enrollment intents use explicit SQL"),
    _migration_index(
        "funder_enrollment_requests", "funder_enrollment_requests_due", "bounded enrollment claims use SQL"
    ),
    _migration_table("funder_policy_changes", "durable authority policy handoffs use explicit SQL"),
    _migration_table("funder_rebuild_runs", "privileged rebuild audit and checkpoints use explicit SQL"),
    _migration_table("llm_request_blobs", "content-addressed request snapshots are raw-SQL storage"),
    _migration_table("llm_request_snapshots", "request snapshot metadata is raw-SQL storage"),
    _migration_table("llm_usage_events", "usage accounting storage is raw-SQL and outbox-managed"),
    _migration_table("persistence_outbox", "transactional outbox DDL is intentionally raw SQL"),
    _migration_table("scheduled_job_executions", "scheduler execution storage is migration-defined"),
    _migration_table("scheduled_jobs", "scheduler definition storage is migration-defined"),
    _migration_column(
        "kb_documents",
        "embedding",
        "pgvector dimension is mirrored by metadata and catalog-checked against migration history",
        expected_type="vector(1536)",
    ),
    _migration_column(
        "kb_documents",
        "title_embedding",
        "pgvector dimension is mirrored by metadata and catalog-checked against migration history",
        expected_type="vector(1536)",
    ),
    _migration_column(
        "kb_documents",
        "description_embedding",
        "pgvector dimension is mirrored by metadata and catalog-checked against migration history",
        expected_type="vector(1536)",
    ),
    _migration_column(
        "kb_documents",
        "context_embedding",
        "pgvector dimension is mirrored by metadata and catalog-checked against migration history",
        expected_type="vector(1536)",
    ),
    _migration_column(
        "memories",
        "content_embedding",
        "hybrid-recall vector dimension is mirrored by metadata and catalog-checked against migration history",
        expected_type="vector(1536)",
    ),
    _migration_column(
        "conversation_parts",
        "content_tsvector",
        "generated expression is catalog-compared because Alembic cannot pass Computed defaults to a custom comparator",
        expected_generated_expression="to_tsvector('english'::regconfig, COALESCE(content, ''::text))",
    ),
    _migration_column(
        "kb_documents",
        "content_tsvector",
        "generated expression is catalog-compared because Alembic cannot pass Computed defaults to a custom comparator",
        expected_generated_expression="to_tsvector('english'::regconfig, content)",
    ),
    _migration_column(
        "memories",
        "content_tsvector",
        "generated expression is catalog-compared because Alembic cannot pass Computed defaults to a custom comparator",
        expected_generated_expression="to_tsvector('english'::regconfig, content)",
    ),
    _migration_index("agents", "uq_agents_name_ci", "case-insensitive expression index"),
    _migration_index("conversations", "idx_conversations_active_updated_at", "partial descending hot-path index"),
    _migration_index(
        "conversation_parts", "idx_cp_cached_result_lookup", "expression index for cached-result provenance"
    ),
    _migration_index("conversation_parts", "idx_cp_injection_lookup", "concurrent partial lookup index"),
    _migration_index("conversation_parts", "idx_cp_visible_messages", "partial visibility expression index"),
    _migration_index("conversation_parts", "ix_conversation_parts_active_seq", "partial active-part index"),
    _migration_index("conversation_parts", "idx_cp_usage_tool_request_started", "concurrent covering usage index"),
    _migration_index("conversation_parts", "idx_cp_usage_sub_agent_request_started", "concurrent covering usage index"),
    _migration_index("conversation_parts", "idx_cp_usage_sub_agent_call_lookup", "concurrent partial usage index"),
    _migration_index("conversation_parts", "idx_cp_usage_parent_child_metrics", "concurrent covering usage index"),
    _migration_index("conversation_parts", "idx_cp_usage_root_agent_steps_started", "concurrent covering usage index"),
    _migration_index("conversation_parts", "idx_cp_usage_root_agent_feedback", "concurrent covering usage index"),
    _migration_index("conversation_runs", "idx_conversation_runs_usage_started", "concurrent covering usage index"),
    _migration_index("kb_documents", "idx_kb_documents_emb_hnsw", "pgvector HNSW operator-class index"),
    _migration_index("kb_documents", "idx_kb_documents_title_hnsw", "pgvector HNSW operator-class index"),
    _migration_index("kb_documents", "idx_kb_documents_description_hnsw", "pgvector HNSW operator-class index"),
    _migration_index("kb_documents", "idx_kb_documents_context_hnsw", "pgvector HNSW operator-class index"),
    _migration_index("memories", "idx_memories_content_embedding_hnsw", "pgvector HNSW operator-class index"),
    _migration_index("llm_configurations", "uq_llm_configs_live_provider", "partial expression index"),
    _retired_column("agent_artifacts", "is_active", _LEGACY_LIFECYCLE, expected_type="boolean"),
    _retired_column("agent_guardrails", "is_active", _LEGACY_LIFECYCLE, expected_type="boolean"),
    _retired_column("agent_knowledge_bases", "is_active", _LEGACY_LIFECYCLE, expected_type="boolean"),
    _retired_column("agent_mcp_servers", "is_active", _LEGACY_LIFECYCLE, expected_type="boolean"),
    _retired_column("agent_skills", "is_active", _LEGACY_LIFECYCLE, expected_type="boolean"),
    _retired_column("agent_subagents", "is_active", _LEGACY_LIFECYCLE, expected_type="boolean"),
    _retired_column("agent_tools", "is_active", _LEGACY_LIFECYCLE, expected_type="boolean"),
    _retired_column("agents", "is_active", _LEGACY_LIFECYCLE, expected_type="boolean"),
    _retired_column("artifacts", "is_active", _LEGACY_LIFECYCLE, expected_type="boolean"),
    _retired_column("conversations", "is_active", _LEGACY_LIFECYCLE, expected_type="boolean"),
    _retired_column("guardrails", "is_active", _LEGACY_LIFECYCLE, expected_type="boolean"),
    _retired_column("knowledge_bases", "is_active", _LEGACY_LIFECYCLE, expected_type="boolean"),
    _retired_column("mention_types", "is_active", _LEGACY_LIFECYCLE, expected_type="boolean"),
    _retired_column("prompt_blocks", "is_active", _LEGACY_LIFECYCLE, expected_type="boolean"),
    _retired_column("skills", "is_active", _LEGACY_LIFECYCLE, expected_type="boolean"),
    _retired_column("slack_user_links", "is_active", _LEGACY_LIFECYCLE, expected_type="boolean"),
    _retired_index("conversations", "idx_conversations_cursor", _LEGACY_LIFECYCLE),
    _retired_index("conversations", "idx_conversations_partition_cursor", _LEGACY_LIFECYCLE),
    _retired_index("conversations", "conversation_topic_eligible_idx", _LEGACY_LIFECYCLE),
    _retired_index("slack_user_links", "uq_slack_user_links_active_user", _LEGACY_LIFECYCLE),
    _retired_index("slack_user_links", "uq_slack_user_links_active_principal", _LEGACY_LIFECYCLE),
    _retired_column("llm_configurations", "is_active", _LEGACY_LIFECYCLE, expected_type="boolean"),
    _retired_column("llm_configurations", "deleted_at", _LEGACY_LIFECYCLE, expected_type=_TIMESTAMPTZ),
    _retired_column("custom_api_integrations", "is_active", _LEGACY_LIFECYCLE, expected_type="boolean"),
    _retired_column("custom_api_integrations", "deleted_at", _LEGACY_LIFECYCLE, expected_type=_TIMESTAMPTZ),
    _retired_column("slack_installations", "is_enabled", _LEGACY_LIFECYCLE, expected_type="boolean"),
    _retired_column("slack_installations", "disabled_at", _LEGACY_LIFECYCLE, expected_type=_TIMESTAMPTZ),
    _retired_index("llm_configurations", "ix_llm_configs_active", _LEGACY_LIFECYCLE),
    _retired_index("llm_configurations", "ix_llm_configs_deleted", _LEGACY_LIFECYCLE),
    _retired_index("custom_api_integrations", "ix_custom_api_integrations_active", _LEGACY_LIFECYCLE),
    _retired_index("slack_installations", "idx_slack_installations_enabled", _LEGACY_LIFECYCLE),
)

_OWNERSHIP_BY_KEY = {entry.key: entry for entry in EXTERNALLY_OWNED_OBJECTS}

MANUAL_REVIEW_CONTRACT: tuple[str, ...] = (
    "JSONB server defaults and object/array shape",
    "partial, expression, covering, concurrent, GIN, and HNSW indexes",
    "pgvector dimensions and operator classes",
    "enum-like CHECK constraints and allowed values",
    "tenant data backfills, rewrites, and destructive data operations",
)


def project_root() -> Path:
    return Path(__file__).resolve().parents[1]


def load_target_metadata() -> MetaData:
    """Use the same declarative metadata as ORM callers without constructing database services."""
    from framework.database.migration_models import Base

    return Base.metadata


def get_database_url(config: Config, *, require_environment: bool = False) -> str:
    """Resolve a synchronous PostgreSQL URL for Alembic and parity inspection."""
    configured_url = config.attributes.get("database_url")
    if configured_url is not None and not isinstance(configured_url, str):
        raise RuntimeError("Alembic database_url attribute must be a string")
    url = configured_url or os.getenv("DATABASE_URL")
    if require_environment and not url:
        raise RuntimeError("DATABASE_URL must be set explicitly for the read-only schema drift check")
    url = url or config.get_main_option("sqlalchemy.url")
    if not url:
        raise RuntimeError("DATABASE_URL or alembic sqlalchemy.url must be configured")
    if url.startswith("postgresql+asyncpg://"):
        return url.replace("postgresql+asyncpg://", "postgresql+psycopg://", 1)
    if url.startswith("postgresql://"):
        return url.replace("postgresql://", "postgresql+psycopg://", 1)
    return url


def _object_location(object_: SchemaItem, type_: str) -> tuple[str, str] | None:
    if type_ == "table":
        name = getattr(object_, "name", None)
        return (name, name) if name else None

    table = getattr(object_, "table", None)
    table_name = getattr(table, "name", None)
    name = getattr(object_, "name", None)
    if type_ == "column" and name is not None and table_name is not None:
        return table_name, name
    if type_ == "index" and name is not None and table_name is not None:
        return table_name, name
    return None


def include_object(
    object_: SchemaItem,
    name: str | None,
    type_: str,
    reflected: bool,
    compare_to: SchemaItem | None,
) -> bool:
    """Exclude registered reflected-only objects and catalog-compared generated columns."""
    del name
    location = _object_location(object_, type_)
    if (reflected or compare_to is not None) and location is not None and type_ == "column":
        table_name, object_name = location
        entry = _OWNERSHIP_BY_KEY.get((type_, table_name, object_name))
        if entry is not None and entry.expected_generated_expression is not None:
            return False
    if not reflected or compare_to is not None:
        return True
    if location is None or type_ not in {"table", "column", "index"}:
        return True
    table_name, object_name = location
    return (type_, table_name, object_name) not in _OWNERSHIP_BY_KEY


def compare_type(
    _context: object,
    inspected_column: sa.Column[object],
    _metadata_column: sa.Column[object],
    _inspected_type: sa.types.TypeEngine[object],
    _metadata_type: sa.types.TypeEngine[object],
) -> bool | None:
    """Delegate normal types to Alembic; catalog-check migration-owned vectors."""
    table_name = inspected_column.table.name
    entry = _OWNERSHIP_BY_KEY.get(("column", table_name, inspected_column.name))
    if entry is not None and entry.expected_type is not None:
        return False
    return None


_CAST_LITERAL = re.compile(r"('(?:[^']|'')*')::([a-z ]+)", re.IGNORECASE)
_NUMERIC_TYPES = (sa.Integer, sa.Numeric, sa.Float)


def _json_number(value: str) -> tuple[str, Decimal]:
    # JSON true and the number one must compare differently.
    return "number", Decimal(value)


def _normalize_server_default(value: str | None, column_type: sa.types.TypeEngine) -> object:
    if value is None:
        return None
    value = value.strip()
    if value.lower() == "current_timestamp":
        return "now()"

    # PostgreSQL renders implicit casts on literal defaults. Only discard a cast
    # to the column's own type. SQL inside a quoted value is application data.
    literal = _CAST_LITERAL.fullmatch(value)
    if literal is not None:
        cast = literal[2].lower().replace("character varying", "varchar")
        if cast == column_type.__visit_name__.lower():
            value = literal[1]
    if column_type.__visit_name__.lower() == "jsonb" and re.fullmatch(r"'(?:[^']|'')*'", value):
        return ("jsonb", json.loads(value[1:-1].replace("''", "'"), parse_int=_json_number, parse_float=_json_number))
    if isinstance(column_type, _NUMERIC_TYPES) and re.fullmatch(r"'-?\d+(?:\.\d+)?'", value):
        return value[1:-1]
    if isinstance(column_type, sa.Boolean) and value.lower() in {"'true'", "'false'"}:
        return value[1:-1].lower()
    return value


def _normalize_generated_expression(value: str) -> str:
    normalized = re.sub(r"::(?:regconfig|text)\b", "", value, flags=re.IGNORECASE)
    return re.sub(r"\s+", "", normalized).lower()


def _render_default(default: sa.DefaultClause | None, context: AutogenContext) -> str | None:
    if default is None:
        return None
    value = sa.literal(default.arg) if isinstance(default.arg, str) else default.arg
    return str(value.compile(dialect=context.dialect, compile_kwargs={"literal_binds": True}))


def _compare_scalar_default(
    context: AutogenContext,
    operation: ops.AlterColumnOp,
    _schema: str | None,
    _table: str,
    _column: str,
    reflected: sa.Column,
    modeled: sa.Column,
) -> util.PriorityDispatchResult:
    # Alembic handles identity and computed expressions separately. Its generic
    # callable-default hook assumes all reflected defaults have an SQL text arg.
    actual, expected = reflected.server_default, modeled.server_default
    if not isinstance(actual, (sa.DefaultClause, type(None))) or not isinstance(
        expected, (sa.DefaultClause, type(None))
    ):
        return util.PriorityDispatchResult.CONTINUE
    actual_sql = _render_default(actual, context)
    expected_sql = _render_default(expected, context)
    if actual_sql is None and expected_sql and expected_sql.startswith("nextval("):
        # Alembic removes owned SERIAL defaults during reflection. Read their expressions
        # from PostgreSQL so a genuinely removed or redirected sequence is still detected.
        sequences = context.opts.get("agentflow_sequence_defaults")
        if sequences is not None:
            actual_sql = sequences().get((_table, _column))
    if _normalize_server_default(actual_sql, reflected.type) != _normalize_server_default(expected_sql, reflected.type):
        operation.modify_server_default = expected
    return util.PriorityDispatchResult.STOP


_scalar_defaults = Plugin("agentflow.scalar_defaults")
_scalar_defaults.add_autogenerate_comparator(
    _compare_scalar_default, "column", "server_default", priority=util.DispatchPriority.MEDIUM
)


def comparison_options(connection: Connection | None = None) -> dict[str, object]:
    """Exclude database-managed partition children from logical table comparison."""
    options = {
        "include_object": include_object,
        "compare_type": compare_type,
        "compare_server_default": True,
        "autogenerate_plugins": ["alembic.*", "agentflow.scalar_defaults"],
    }
    if connection is not None:

        @cache
        def partition_names() -> set[str]:
            return set(
                connection.scalars(
                    sa.text("""
                SELECT c.relname FROM pg_class c
                WHERE c.relispartition AND c.relnamespace = current_schema()::regnamespace
            """)
                )
            )

        @cache
        def inherited_foreign_keys() -> set[tuple[str, str]]:
            return set(
                connection.execute(
                    sa.text("""
                SELECT conrelid::regclass::text, conname FROM pg_constraint
                WHERE contype='f' AND conparentid<>0 AND connamespace=current_schema()::regnamespace
            """)
                ).tuples()
            )

        @cache
        def sequence_defaults() -> dict[tuple[str, str], str]:
            return {
                (table, column): expression
                for table, column, expression in connection.execute(
                    sa.text("""
                    SELECT t.relname, c.attname, pg_get_expr(d.adbin, d.adrelid)
                    FROM pg_attrdef d JOIN pg_class t ON t.oid=d.adrelid
                    JOIN pg_attribute c ON c.attrelid=t.oid AND c.attnum=d.adnum
                    WHERE t.relnamespace=current_schema()::regnamespace
                      AND pg_get_expr(d.adbin, d.adrelid) LIKE 'nextval(%'
                """)
                )
            }

        def include_name(name: str | None, kind: str, parents: dict) -> bool:
            if kind == "foreign_key_constraint":
                return (parents["table_name"], name) not in inherited_foreign_keys()
            return kind != "table" or name not in partition_names()

        options["agentflow_sequence_defaults"] = sequence_defaults
        options["include_name"] = include_name
    return options


def _is_mapped(metadata: MetaData, entry: ExternallyOwnedObject) -> bool:
    table = metadata.tables.get(entry.table_name)
    if table is None:
        return False
    if entry.kind == "column":
        return entry.name in table.columns
    return entry.kind == "index" and any(index.name == entry.name for index in table.indexes)


def validate_contract(metadata: MetaData) -> list[str]:
    """Validate registry shape independently of a database connection."""
    issues: list[str] = []
    all_keys = {entry.key for entry in EXTERNALLY_OWNED_OBJECTS}
    seen: set[tuple[SchemaObjectKind, str, str]] = set()
    for entry in EXTERNALLY_OWNED_OBJECTS:
        if entry.key in seen:
            issues.append(f"duplicate ownership entry: {entry.kind} {entry.table_name}.{entry.name}")
        seen.add(entry.key)
        if not _IDENTIFIER_RE.fullmatch(entry.table_name) or not _IDENTIFIER_RE.fullmatch(entry.name):
            issues.append(f"invalid ownership identifier: {entry.kind} {entry.table_name}.{entry.name}")
        if not entry.reason.strip():
            issues.append(f"missing ownership rationale: {entry.kind} {entry.table_name}.{entry.name}")
        if (
            entry.kind != "table"
            and entry.table_name not in metadata.tables
            and (
                "table",
                entry.table_name,
                entry.table_name,
            )
            not in all_keys
        ):
            issues.append(f"ownership entry has no modeled or externally owned table: {entry.table_name}.{entry.name}")
        if entry.expected_type is not None and entry.kind != "column":
            issues.append(f"expected_type is only valid for columns: {entry.table_name}.{entry.name}")
        if entry.owner == "retired" and _is_mapped(metadata, entry):
            issues.append(
                f"retired {entry.kind} is mapped again; remove its ownership entry: {entry.table_name}.{entry.name}"
            )
        if entry.expected_generated_expression is not None:
            if entry.kind != "column":
                issues.append(
                    f"expected_generated_expression is only valid for columns: {entry.table_name}.{entry.name}"
                )
            elif entry.table_name in metadata.tables:
                column = metadata.tables[entry.table_name].columns.get(entry.name)
                if column is None or column.computed is None:
                    issues.append(
                        f"generated-expression ownership entry has no computed metadata column: "
                        f"{entry.table_name}.{entry.name}"
                    )
                elif _normalize_generated_expression(str(column.computed.sqltext)) != _normalize_generated_expression(
                    entry.expected_generated_expression
                ):
                    issues.append(
                        f"unexpected metadata generated expression for {entry.table_name}.{entry.name}: "
                        f"expected {entry.expected_generated_expression}, found {column.computed.sqltext}"
                    )
    return sorted(issues)


def metadata_coverage_gaps(metadata: MetaData) -> list[str]:
    """Report temporary ownership exceptions that lack metadata parity."""
    gaps: list[str] = []
    for entry in EXTERNALLY_OWNED_OBJECTS:
        if entry.owner == "retired":  # deliberately unmapped until its contract revision drops it
            continue
        table = metadata.tables.get(entry.table_name)
        if entry.kind == "table" and table is None:
            gaps.append(f"table {entry.table_name} has no metadata mapping")
        elif entry.kind == "column" and table is not None and entry.name not in table.columns:
            gaps.append(f"column {entry.table_name}.{entry.name} has no metadata mapping")
    return sorted(gaps)


def catalog_contract_issues(connection: Connection, *, schema: str = "public") -> list[str]:
    """Check registered objects through read-only PostgreSQL catalog queries."""
    rows = connection.execute(
        sa.text(
            """
            SELECT 'table' AS kind, table_class.relname AS table_name,
                   table_class.relname AS object_name, NULL::text AS formatted_type,
                   NULL::text AS generated_expression
              FROM pg_catalog.pg_class AS table_class
              JOIN pg_catalog.pg_namespace AS namespace ON namespace.oid = table_class.relnamespace
             WHERE namespace.nspname = :schema AND table_class.relkind IN ('r', 'p')
            UNION ALL
            SELECT 'column' AS kind, table_class.relname AS table_name,
                   attribute.attname AS object_name,
                   pg_catalog.format_type(attribute.atttypid, attribute.atttypmod) AS formatted_type,
                   CASE
                       WHEN attribute.attgenerated <> ''
                       THEN pg_catalog.pg_get_expr(attribute_default.adbin, attribute_default.adrelid)
                       ELSE NULL
                   END AS generated_expression
              FROM pg_catalog.pg_attribute AS attribute
              JOIN pg_catalog.pg_class AS table_class ON table_class.oid = attribute.attrelid
              JOIN pg_catalog.pg_namespace AS namespace ON namespace.oid = table_class.relnamespace
              LEFT JOIN pg_catalog.pg_attrdef AS attribute_default
                ON attribute_default.adrelid = attribute.attrelid
               AND attribute_default.adnum = attribute.attnum
             WHERE namespace.nspname = :schema
               AND table_class.relkind IN ('r', 'p')
               AND attribute.attnum > 0 AND NOT attribute.attisdropped
            UNION ALL
            SELECT 'index' AS kind, table_class.relname AS table_name,
                   index_class.relname AS object_name, NULL::text AS formatted_type,
                   NULL::text AS generated_expression
              FROM pg_catalog.pg_index AS index_entry
              JOIN pg_catalog.pg_class AS index_class ON index_class.oid = index_entry.indexrelid
              JOIN pg_catalog.pg_class AS table_class ON table_class.oid = index_entry.indrelid
              JOIN pg_catalog.pg_namespace AS namespace ON namespace.oid = table_class.relnamespace
             WHERE namespace.nspname = :schema
            """
        ),
        {"schema": schema},
    )
    catalog = {
        (row.kind, row.table_name, row.object_name): (row.formatted_type, row.generated_expression) for row in rows
    }

    issues: list[str] = []
    for entry in EXTERNALLY_OWNED_OBJECTS:
        if entry.key not in catalog:
            issues.append(f"missing {entry.owner}-owned {entry.kind}: {entry.table_name}.{entry.name}")
            continue
        actual = catalog[entry.key]
        actual_type, actual_generated_expression = actual
        if entry.expected_type is not None and actual_type != entry.expected_type:
            issues.append(
                f"unexpected type for {entry.owner}-owned column {entry.table_name}.{entry.name}: "
                f"expected {entry.expected_type}, found {actual_type}"
            )
        if entry.expected_generated_expression is not None and (
            actual_generated_expression is None
            or _normalize_generated_expression(actual_generated_expression)
            != _normalize_generated_expression(entry.expected_generated_expression)
        ):
            issues.append(
                f"unexpected generated expression for {entry.owner}-owned column {entry.table_name}.{entry.name}: "
                f"expected {entry.expected_generated_expression}, found {actual_generated_expression}"
            )
    return sorted(issues)


def iter_operations(container: ops.OpContainer) -> Iterator[ops.MigrateOperation]:
    for operation in container.ops:
        if isinstance(operation, ops.OpContainer):
            yield from iter_operations(operation)
        else:
            yield operation


def describe_operation(operation: ops.MigrateOperation) -> str:
    """Return a stable, human-readable description of an autogenerate op."""
    if isinstance(operation, ops.DropTableOp):
        return f"drop table {operation.table_name}"
    if isinstance(operation, ops.DropColumnOp):
        return f"drop column {operation.table_name}.{operation.column_name}"
    if isinstance(operation, ops.DropIndexOp):
        return f"drop index {operation.table_name}.{operation.index_name}"
    if isinstance(operation, ops.DropConstraintOp):
        constraint_type = operation.constraint_type or "unknown"
        return f"drop {constraint_type} constraint {operation.table_name}.{operation.constraint_name}"
    if isinstance(operation, ops.CreateTableOp):
        return f"create table {operation.table_name}"
    if isinstance(operation, ops.AddColumnOp):
        return f"add column {operation.table_name}.{operation.column.name}"
    if isinstance(operation, ops.CreateIndexOp):
        return f"create index {operation.table_name}.{operation.index_name}"
    if isinstance(operation, ops.CreateForeignKeyOp):
        return f"create foreign key {operation.source_table}.{operation.constraint_name}"
    if isinstance(operation, ops.CreateUniqueConstraintOp):
        return f"create unique constraint {operation.table_name}.{operation.constraint_name}"
    if isinstance(operation, ops.CreateCheckConstraintOp):
        return f"create check constraint {operation.table_name}.{operation.constraint_name}"
    if isinstance(operation, ops.AlterColumnOp):
        changes: list[str] = []
        if operation.modify_type is not None:
            changes.append("type")
        if operation.modify_nullable is not None:
            changes.append("nullable")
        if operation.modify_server_default is not False:
            changes.append("server_default")
        change_text = ",".join(changes) or "attributes"
        return f"alter column {operation.table_name}.{operation.column_name} ({change_text})"
    return operation.__class__.__name__


def operation_descriptions(containers: Iterable[ops.OpContainer]) -> list[str]:
    return sorted(describe_operation(operation) for container in containers for operation in iter_operations(container))


def unsafe_operation_descriptions(containers: Iterable[ops.OpContainer]) -> list[str]:
    destructive_types = (ops.DropTableOp, ops.DropColumnOp, ops.DropIndexOp, ops.DropConstraintOp)

    def is_unsafe(operation: ops.MigrateOperation) -> bool:
        if isinstance(operation, destructive_types):
            return True
        if not isinstance(operation, ops.AlterColumnOp):
            return False
        return (
            operation.modify_type is not None
            or operation.modify_nullable is False
            or operation.modify_server_default is not False
        )

    return sorted(
        describe_operation(operation)
        for container in containers
        for operation in iter_operations(container)
        if is_unsafe(operation)
    )


def process_revision_directives(_context: object, _revision: object, directives: list[object]) -> None:
    """Refuse to write autogenerated revisions containing destructive DDL."""
    if not directives or not isinstance(directives[0], ops.MigrationScript):
        return
    script = directives[0]
    unsafe = unsafe_operation_descriptions(script.upgrade_ops_list)
    if not unsafe:
        return
    rendered = "\n".join(f"  - {description}" for description in unsafe)
    raise util.CommandError(
        "Alembic autogenerate found destructive operations and did not create a revision.\n"
        f"{rendered}\n"
        "Reconcile model/schema ownership or hand-author the reviewed migration."
    )
