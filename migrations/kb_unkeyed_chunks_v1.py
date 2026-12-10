"""Rewrite ``kb_documents`` rows that fail the ``NOT VALID`` source-key check from ``0133``.

``0133_require_kb_source_object_keys`` added ``ck_kb_documents_source_object_key`` (``s3_key`` present and trimmed)
``NOT VALID``: rows written before it, without a source-object key, were kept, and the check applies only to rows
inserted or updated afterwards. PostgreSQL checks the new version of every row an ``UPDATE`` touches, so a data
back-fill that sets any column on such a row raises ``CheckViolation``, and the deploy stops mid-migration. This
happened on dev-next on 2026-12-10 (``0489``, a test row with a NULL ``s3_key``).

:func:`rewrite_unkeyed` applies a back-fill's ``SET`` to those rows only. It suspends the check for one PL/pgSQL
``DO`` statement: dropping the check, updating the rows and adding the check back ``NOT VALID`` run as one statement,
so they commit or roll back together, in or out of an autocommit block, and the check is never left missing. The rows
are kept as they are apart from the ``SET``: nothing is deleted and no ``s3_key`` is made up. A tenant without such
rows runs one ``SELECT`` and changes nothing.

The batched back-fill that covers every other row excludes these rows in its own batch predicate with
:data:`KEYED_SQL`, because its ``UPDATE`` would raise on them.

Revisions import this module, so it is append-only: a behaviour change ships as ``kb_unkeyed_chunks_v2``.
"""

from __future__ import annotations

import logging

from alembic import op
import sqlalchemy as sa

logger = logging.getLogger("alembic.runtime.migration")

CHECK_NAME = "ck_kb_documents_source_object_key"
# The 0133 check expression, on the row alias ``d``. A row passes it when this is TRUE.
KEYED_SQL = "(d.s3_key IS NOT NULL AND d.s3_key <> '' AND btrim(d.s3_key) = d.s3_key)"
_CHECK_SQL = "s3_key IS NOT NULL AND s3_key <> '' AND btrim(s3_key) = s3_key"


def rewrite_unkeyed(name: str, *, set_sql: str, needs_sql: str) -> int:
    """Run ``UPDATE kb_documents AS d SET <set_sql>`` on rows that fail the 0133 check and match ``needs_sql``.

    ``set_sql`` and ``needs_sql`` may use ``d`` (the chunk) and ``k`` (its ``knowledge_bases`` row). ``needs_sql``
    must be false once a row is rewritten, so a rerun finds nothing. Returns the number of rows found to rewrite.
    """
    bind = op.get_bind()
    scope = f"FROM kb_documents AS d JOIN knowledge_bases AS k ON k.id = d.kb_id WHERE {KEYED_SQL} IS NOT TRUE"
    count = int(bind.execute(sa.text(f"SELECT count(*) {scope} AND ({needs_sql})")).scalar_one())
    if count == 0:
        return 0
    logger.warning(
        "%s: %d kb_documents row(s) without a valid s3_key fail %s; rewriting them with the check suspended "
        "for one statement (the rows are kept; audit them with the query in docs/kb-unkeyed-chunks.md)",
        name,
        count,
        CHECK_NAME,
    )
    # allow[MIG-5/hot-table:bounded-rows]: only rows that predate the 0133 check and lack a source key; counted above.
    op.execute(
        sa.text(
            f"""
            DO $kb_unkeyed$
            DECLARE
                had_check boolean;
            BEGIN
                SELECT EXISTS (
                    SELECT 1 FROM pg_constraint
                    WHERE conname = '{CHECK_NAME}' AND conrelid = 'kb_documents'::regclass
                ) INTO had_check;
                IF had_check THEN
                    ALTER TABLE kb_documents DROP CONSTRAINT {CHECK_NAME};
                END IF;
                UPDATE kb_documents AS d SET {set_sql}
                FROM knowledge_bases AS k
                WHERE k.id = d.kb_id AND {KEYED_SQL} IS NOT TRUE AND ({needs_sql});
                IF had_check THEN
                    ALTER TABLE kb_documents ADD CONSTRAINT {CHECK_NAME} CHECK ({_CHECK_SQL}) NOT VALID;
                END IF;
            END
            $kb_unkeyed$
            """
        )
    )
    return count
