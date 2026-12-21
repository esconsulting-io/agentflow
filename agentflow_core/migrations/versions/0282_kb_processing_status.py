"""Move every KB processing status to one source-independent location.

Pause KB mutations and drain old workers before applying this tenant migration.
Only runtimes using the canonical field may run after it commits.
"""

from alembic import op
import sqlalchemy as sa

revision = "0282_kb_processing_status"
down_revision = "0281_agent_kb_retrieval_options"
branch_labels = None
depends_on = None
backward_compatible = False


def _status(expression: str) -> str:
    return f"""CASE
        WHEN {expression} IS NULL OR {expression} = 'null'::jsonb
          OR (jsonb_typeof({expression}) = 'string' AND {expression} #>> '{{}}' ~ '^[[:space:]]*$')
            THEN 'null'::jsonb
        WHEN {expression} IN ('"completed"'::jsonb, '"complete"'::jsonb) THEN '"ready"'::jsonb
        ELSE {expression} END"""


_ROWS = f"""
    WITH raw AS (
        SELECT id, config, COALESCE(NULLIF(config->'source_config', 'null'::jsonb), '{{}}'::jsonb) AS source
        FROM knowledge_bases
    ), states AS (
        SELECT *, source->'processing_status' AS canonical_raw,
               source#>'{{website,processing_status}}' AS website_raw,
               {_status("source->'processing_status'")} AS canonical,
               {_status("source#>'{website,processing_status}'")} AS website
        FROM raw
    )
"""


def upgrade() -> None:
    connection = op.get_bind()
    connection.execute(sa.text("LOCK TABLE knowledge_bases IN SHARE ROW EXCLUSIVE MODE"))
    malformed = connection.execute(
        sa.text(
            _ROWS
            + """
        SELECT id FROM states
        WHERE jsonb_typeof(config) IS DISTINCT FROM 'object'
           OR jsonb_typeof(source) IS DISTINCT FROM 'object'
           OR jsonb_typeof(canonical_raw) NOT IN ('string', 'null')
           OR jsonb_typeof(website_raw) NOT IN ('string', 'null')
        LIMIT 1
    """
        )
    ).first()
    if malformed is not None:
        raise RuntimeError(f"Malformed knowledge-base processing status configuration: {malformed[0]}")
    conflict = connection.execute(
        sa.text(
            _ROWS
            + """
        SELECT id FROM states
        WHERE source ? 'processing_status' AND (source->'website') ? 'processing_status'
          AND canonical IS DISTINCT FROM website
        LIMIT 1
    """
        )
    ).first()
    if conflict is not None:
        raise RuntimeError(f"Conflicting knowledge-base processing statuses: {conflict[0]}")
    connection.execute(
        sa.text(
            _ROWS
            + """
        , migrated AS (
            SELECT id, jsonb_set(config, '{source_config}',
                (source #- '{website,processing_status}') || jsonb_build_object('processing_status',
                    CASE WHEN source ? 'processing_status' THEN canonical ELSE website END), true) AS config
            FROM states
        )
        UPDATE knowledge_bases k SET config = m.config
        FROM migrated m WHERE k.id = m.id AND k.config IS DISTINCT FROM m.config
    """
        )
    )


def downgrade() -> None:
    # This data conversion is permanent. Unrelated schema downgrades may proceed,
    # but must not recreate the old field or discard recorded processing outcomes.
    # A runtime rollback still requires a canonical-storage-compatible build.
    pass
