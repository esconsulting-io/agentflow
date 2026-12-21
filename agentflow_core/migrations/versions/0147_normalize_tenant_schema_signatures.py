"""Remove orphaned columns from drifted tenant schemas.

Active tenant databases at the same Alembic revision have three observed
signatures: both orphaned columns, neither column, or only
``conversation_markers.expires_at``. Neither column belongs to the repository
schema. Guard the observed metadata and persisted values before removing any
column so an unknown tenant signature fails loudly instead of losing data.

Revision ID: 0147_normalize_tenant_schema_signatures
Revises: 0146_index_usage_hardening, 0146_agent_prompt_chips
"""

from __future__ import annotations

from typing import Any

from alembic import op
import sqlalchemy as sa

revision = "0147_normalize_tenant_schema_signatures"
down_revision = ("0146_index_usage_hardening", "0146_agent_prompt_chips")
branch_labels = None
depends_on = None
backward_compatible = False

_PRESERVE_RECENT_TURNS = ("agents", "preserve_recent_turns")
_CONVERSATION_MARKER_EXPIRES_AT = ("conversation_markers", "expires_at")
_TARGET_COLUMNS = (_PRESERVE_RECENT_TURNS, _CONVERSATION_MARKER_EXPIRES_AT)
_ALLOWED_SIGNATURES = frozenset(
    {
        frozenset(),
        frozenset({_CONVERSATION_MARKER_EXPIRES_AT}),
        frozenset({_PRESERVE_RECENT_TURNS, _CONVERSATION_MARKER_EXPIRES_AT}),
    }
)
_EXPECTED_TYPES = {
    _PRESERVE_RECENT_TURNS: frozenset({"integer"}),
    _CONVERSATION_MARKER_EXPIRES_AT: frozenset(
        {
            "timestamp with time zone",
            "timestamp without time zone",
        }
    ),
}


def _render_signature(signature: frozenset[tuple[str, str]]) -> str:
    if not signature:
        return "neither orphaned column"
    return ", ".join(f"{table}.{column}" for table, column in sorted(signature))


def _schema_signature(bind: Any) -> frozenset[tuple[str, str]]:
    missing_tables = (
        bind.execute(
            sa.text(
                """
                SELECT required.table_name
                FROM (
                    VALUES ('agents'), ('conversation_markers')
                ) AS required(table_name)
                WHERE NOT EXISTS (
                    SELECT 1
                    FROM information_schema.tables AS existing
                    WHERE existing.table_schema = current_schema()
                      AND existing.table_name = required.table_name
                      AND existing.table_type = 'BASE TABLE'
                )
                ORDER BY required.table_name
                """
            )
        )
        .scalars()
        .all()
    )
    if missing_tables:
        rendered = ", ".join(str(table_name) for table_name in missing_tables)
        raise RuntimeError(f"Cannot normalize tenant schema; required base table(s) missing: {rendered}")

    rows = (
        bind.execute(
            sa.text(
                """
                SELECT table_name, column_name, data_type
                FROM information_schema.columns
                WHERE table_schema = current_schema()
                  AND (table_name, column_name) IN (
                      ('agents', 'preserve_recent_turns'),
                      ('conversation_markers', 'expires_at')
                  )
                ORDER BY table_name, column_name
                """
            )
        )
        .mappings()
        .all()
    )
    column_types = {(str(row["table_name"]), str(row["column_name"])): str(row["data_type"]) for row in rows}
    signature = frozenset(column_types)
    if signature not in _ALLOWED_SIGNATURES:
        raise RuntimeError(f"Cannot normalize unrecognized tenant schema signature: {_render_signature(signature)}")

    for target, actual_type in column_types.items():
        if actual_type not in _EXPECTED_TYPES[target]:
            table_name, column_name = target
            expected = ", ".join(sorted(_EXPECTED_TYPES[target]))
            raise RuntimeError(
                f"Cannot remove {table_name}.{column_name}; expected type {expected}, found {actual_type}"
            )
    return signature


def _guard_orphaned_values(bind: Any, signature: frozenset[tuple[str, str]]) -> None:
    if _PRESERVE_RECENT_TURNS in signature:
        has_unexpected_value = bind.execute(
            sa.text("SELECT EXISTS (SELECT 1 FROM agents WHERE preserve_recent_turns IS DISTINCT FROM 10)")
        ).scalar_one()
        if has_unexpected_value:
            raise RuntimeError(
                "Cannot remove agents.preserve_recent_turns; at least one row does not contain "
                "the expected orphaned value 10"
            )

    if _CONVERSATION_MARKER_EXPIRES_AT in signature:
        has_populated_value = bind.execute(
            sa.text("SELECT EXISTS (SELECT 1 FROM conversation_markers WHERE expires_at IS NOT NULL)")
        ).scalar_one()
        if has_populated_value:
            raise RuntimeError(
                "Cannot remove conversation_markers.expires_at; at least one row contains a non-null value"
            )


def upgrade() -> None:
    bind = op.get_bind()
    signature = _schema_signature(bind)
    _guard_orphaned_values(bind, signature)

    for table_name, column_name in _TARGET_COLUMNS:
        if (table_name, column_name) in signature:
            op.drop_column(table_name, column_name)


def downgrade() -> None:
    # Intentionally inert: these columns never belonged to the revision-0146
    # repository schema, and their dropped values cannot be reconstructed.
    # Recreating them would reintroduce the drift this migration normalizes.
    pass
