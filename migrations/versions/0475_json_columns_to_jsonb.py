"""Store the last six plain ``json`` columns as ``jsonb`` with a ``jsonb_typeof`` CHECK (CQ-034, rulebook DATA-3).

A top-level JSON ``null`` becomes SQL NULL (``agents.llm_config`` becomes ``{}``). So does a falsy value of the wrong
type (``[]``, ``false``, ``0``, ``""``), which every reader already treated as absent (``value or {}``). A document
``jsonb`` cannot hold (a ``\\u0000`` or lone-surrogate escape, which plain ``json`` accepted) has those escapes
replaced by ``\\ufffd``. Any other row of the wrong type stops the upgrade with a count, so no value is guessed away.
"""

from alembic import op
import sqlalchemy as sa

revision = "0475_json_columns_to_jsonb"
down_revision = "0457_memory_controls"
branch_labels = None
depends_on = None
backward_compatible = True

# (table, column, jsonb_typeof the column must hold, NOT NULL default or None)
_COLUMNS = (
    ("agents", "llm_config", "object", "'{}'::jsonb"),
    ("agents", "additional_context", "object", None),
    ("agents", "extra_metadata", "object", None),
    ("attachments", "extra_metadata", "object", None),
    ("execution_metrics", "models_used", "array", None),
    ("execution_metrics", "custom_metrics", "object", None),
)

_TO_JSONB = r"""
CREATE FUNCTION pg_temp.af_0475_to_jsonb(value json, kind text) RETURNS jsonb
LANGUAGE plpgsql IMMUTABLE AS $$
BEGIN
    IF value IS NULL OR json_typeof(value) = 'null' THEN
        RETURN NULL;
    END IF;
    IF json_typeof(value) <> kind AND value::text ~ '^\s*(\[\s*\]|false|0|"")\s*$' THEN
        RETURN NULL;
    END IF;
    BEGIN
        RETURN value::jsonb;
    EXCEPTION WHEN untranslatable_character OR invalid_text_representation THEN
        RETURN regexp_replace(value::text, '\\u(0000|[dD][89a-fA-F][0-9a-fA-F]{2})', '\\ufffd', 'g')::jsonb;
    END;
END;
$$
"""


def _constraint(table: str, column: str) -> str:
    return f"ck_{table}_{column}_jsonb_type"


def upgrade() -> None:
    bind = op.get_bind()
    op.execute(_TO_JSONB)
    offenders = []
    for table, column, kind, _default in _COLUMNS:
        count = bind.execute(
            sa.text(
                f"SELECT count(*) FROM {table} "  # noqa: S608  # QRY-5: table/column/kind come from _COLUMNS above
                f"WHERE {column} IS NOT NULL AND json_typeof({column}) NOT IN ('null', :kind) "
                f"AND pg_temp.af_0475_to_jsonb({column}, :kind) IS NOT NULL"
            ),
            {"kind": kind},
        ).scalar_one()
        if count:
            offenders.append(f"{table}.{column}: {count} row(s) not a JSON {kind}")
    if offenders:
        raise RuntimeError(
            "0475 converts these columns to jsonb with a type CHECK; fix or clear these rows first: "
            + "; ".join(offenders)
        )

    for table, column, kind, default in _COLUMNS:
        converted = f"pg_temp.af_0475_to_jsonb({column}, '{kind}')"
        if default is not None:
            converted = f"COALESCE({converted}, {default})"
            op.execute(f"ALTER TABLE {table} ALTER COLUMN {column} DROP DEFAULT")
        check = f"jsonb_typeof({column}) = '{kind}'"
        if default is None:
            check = f"{column} IS NULL OR {check}"
        # One ALTER per table column: the rewrite and the CHECK share the same table scan.
        op.execute(
            f"ALTER TABLE {table} ALTER COLUMN {column} TYPE jsonb USING {converted}, "
            f"ADD CONSTRAINT {_constraint(table, column)} CHECK ({check})"
        )
        if default is not None:
            op.execute(f"ALTER TABLE {table} ALTER COLUMN {column} SET DEFAULT {default}")
    op.execute("DROP FUNCTION pg_temp.af_0475_to_jsonb(json, text)")


def downgrade() -> None:
    for table, column, _kind, default in reversed(_COLUMNS):
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT {_constraint(table, column)}")
        if default is not None:
            op.execute(f"ALTER TABLE {table} ALTER COLUMN {column} DROP DEFAULT")
        op.execute(f"ALTER TABLE {table} ALTER COLUMN {column} TYPE json USING {column}::json")
        if default is not None:
            op.execute(f"ALTER TABLE {table} ALTER COLUMN {column} SET DEFAULT '{{}}'::json")
