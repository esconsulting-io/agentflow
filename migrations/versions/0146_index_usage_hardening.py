"""Remove redundant indexes and cover active scheduled-execution recovery.

Revision ID: 0146_index_usage_hardening
Revises: 0145_knowledge_base_availability
"""

from alembic import op
import sqlalchemy as sa

revision = "0146_index_usage_hardening"
down_revision = "0145_knowledge_base_availability"
branch_labels = None
depends_on = None
backward_compatible = False


_REDUNDANT_INDEX_REPLACEMENTS = (
    ("idx_artifacts_name", "artifact_types_name_key", "artifacts", ("name",), True),
    ("idx_goal_events_goal_sequence", "uq_goal_events_goal_sequence", "goal_events", ("goal_id", "sequence"), True),
    ("idx_kb_documents_doc_idx", "uq_kb_document_chunk", "kb_documents", ("kb_id", "document_id", "chunk_index"), True),
    ("idx_kb_documents_kb", "idx_kb_documents_kb_id", "kb_documents", ("kb_id",), False),
    ("idx_knowledge_bases_name", "uq_knowledge_bases_name", "knowledge_bases", ("name",), True),
    ("idx_skills_name", "skills_name_key", "skills", ("name",), True),
    ("idx_tools_name_unique", "uq_tools_name", "tools", ("name",), True),
    ("idx_user_settings_user_id", "uq_user_settings_user_id", "user_settings", ("user_id",), True),
    ("ix_llm_configs_uuid", "uq_llm_configurations_uuid", "llm_configurations", ("uuid",), True),
    (
        "ix_scoped_config_overrides_scope",
        "uq_scoped_config_overrides_provider_scope",
        "scoped_config_overrides",
        ("provider", "scope_type", "scope_id"),
        True,
    ),
    (
        "ix_tenant_mappings_external_scope",
        "uq_tenant_mappings_provider_external_scope",
        "tenant_mappings",
        ("provider", "external_scope_type", "external_scope_id"),
        True,
    ),
)

_REDUNDANT_INDEXES = tuple(redundant for redundant, *_replacement in _REDUNDANT_INDEX_REPLACEMENTS)

_DOWNGRADE_INDEXES = (
    "CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS idx_artifacts_name ON artifacts (name);",
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_goal_events_goal_sequence ON goal_events (goal_id, sequence);",
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_kb_documents_doc_idx "
    "ON kb_documents (kb_id, document_id, chunk_index);",
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_kb_documents_kb ON kb_documents (kb_id);",
    "CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS idx_knowledge_bases_name ON knowledge_bases (name);",
    "CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS idx_skills_name ON skills (name);",
    "CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS idx_tools_name_unique ON tools (name);",
    "CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS idx_user_settings_user_id ON user_settings (user_id);",
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_llm_configs_uuid ON llm_configurations (uuid);",
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_scoped_config_overrides_scope "
    "ON scoped_config_overrides (provider, scope_type, scope_id);",
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_tenant_mappings_external_scope "
    "ON tenant_mappings (provider, external_scope_type, external_scope_id);",
)


def _assert_replacement_indexes_are_valid() -> None:
    replacement_values = ",\n                        ".join(
        (
            f"('{redundant}', '{replacement}', '{table_name}', "
            f"ARRAY[{', '.join(repr(column) for column in columns)}]::text[], {str(unique).lower()})"
        )
        for redundant, replacement, table_name, columns, unique in _REDUNDANT_INDEX_REPLACEMENTS
    )
    op.execute(
        sa.text(
            f"""
            DO $$
            DECLARE
                missing_indexes text;
            BEGIN
                SELECT string_agg(
                    replacement.redundant_index || ' -> ' || replacement.replacement_index,
                    ', ' ORDER BY replacement.redundant_index
                )
                INTO missing_indexes
                FROM (
                    VALUES
                        {replacement_values}
                ) AS replacement(
                    redundant_index,
                    replacement_index,
                    table_name,
                    expected_columns,
                    expected_unique
                )
                WHERE EXISTS (
                    SELECT 1
                    FROM pg_class redundant_index
                    JOIN pg_namespace namespace ON namespace.oid = redundant_index.relnamespace
                    WHERE namespace.nspname = current_schema()
                      AND redundant_index.relname = replacement.redundant_index
                      AND redundant_index.relkind = 'i'
                )
                  AND NOT EXISTS (
                    SELECT 1
                    FROM pg_class index_class
                    JOIN pg_index index_metadata ON index_metadata.indexrelid = index_class.oid
                    JOIN pg_class table_class ON table_class.oid = index_metadata.indrelid
                    JOIN pg_namespace namespace ON namespace.oid = table_class.relnamespace
                    JOIN pg_am access_method ON access_method.oid = index_class.relam
                    WHERE namespace.nspname = current_schema()
                      AND table_class.relname = replacement.table_name
                      AND index_class.relname = replacement.replacement_index
                      AND access_method.amname = 'btree'
                      AND index_metadata.indisvalid
                      AND index_metadata.indisready
                      AND index_metadata.indisunique = replacement.expected_unique
                      AND index_metadata.indpred IS NULL
                      AND index_metadata.indexprs IS NULL
                      AND index_metadata.indnkeyatts = cardinality(replacement.expected_columns)
                      AND (
                          SELECT array_agg(attribute.attname::text ORDER BY index_key.ordinality)
                          FROM unnest(index_metadata.indkey::smallint[]) WITH ORDINALITY
                              AS index_key(attribute_number, ordinality)
                          JOIN pg_attribute attribute
                            ON attribute.attrelid = index_metadata.indrelid
                           AND attribute.attnum = index_key.attribute_number
                          WHERE index_key.ordinality <= index_metadata.indnkeyatts
                      ) = replacement.expected_columns
                );

                IF missing_indexes IS NOT NULL THEN
                    RAISE EXCEPTION
                        'Cannot remove redundant indexes; exact valid replacements missing: %',
                        missing_indexes;
                END IF;
            END
            $$;
            """
        )
    )


def upgrade() -> None:
    _assert_replacement_indexes_are_valid()

    with op.get_context().autocommit_block():
        # The reaper polls active executions continuously while completed
        # history accumulates, so keep the index limited to claimable rows.
        op.execute(
            sa.text(
                """
                CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_scheduled_job_executions_active_started
                ON scheduled_job_executions (tenant_id, status, started_at)
                WHERE status IN ('queued', 'running')
                """
            )
        )
        for index_name in _REDUNDANT_INDEXES:
            op.execute(sa.text(f"DROP INDEX CONCURRENTLY IF EXISTS {index_name};"))


def downgrade() -> None:
    with op.get_context().autocommit_block():
        for statement in _DOWNGRADE_INDEXES:
            op.execute(sa.text(statement))
        op.execute(sa.text("DROP INDEX CONCURRENTLY IF EXISTS idx_scheduled_job_executions_active_started;"))
