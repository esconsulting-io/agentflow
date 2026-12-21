"""Fill ``kb_documents.embedding_model`` on write for releases that do not set it (CQ-098 contract step, part 1 of 2).

``0500_kb_chunk_embedding_model_required`` makes the column NOT NULL. A writer from a release before ``0488``
(``v0.8.0`` and older) inserts chunks without ``embedding_model``, and such a writer can still be serving while this
release rolls in, or be the release a self-hoster upgrades from. This BEFORE INSERT OR UPDATE trigger gives those rows
the model ``0489_kb_chunk_embedding_space_fill`` gave existing rows, so they satisfy the constraint instead of
failing: ``embedding_model``, when NULL, takes the KB's ``config->>'embedding_model'``. Every KB config carries a
non-empty model (``0367_kb_exact_settings``, ``KnowledgeBaseSettings.embedding_model``) and ``kb_id`` references
``knowledge_bases``, so the lookup always finds one.

``kb_cache_fingerprint`` is deliberately not filled: a copy taken from ``chunk_metadata`` on insert would go stale
when that release later rewrites the metadata fingerprint, and a stale typed fingerprint that looks current skips a
needed rebuild, while a NULL one only causes an extra rebuild.

A value the writer set is never replaced, so writers of this release are unaffected. The trigger is created before
``0500`` refills older NULL rows, so no NULL row can appear behind that refill. It stays until a later
contract revision drops it, once no supported upgrade starts from a release that omits the column.
"""

from alembic import op

revision = "0499_kb_chunk_embedding_model_fill_trigger"
down_revision = "0498_restore_legacy_lifecycle_columns"
branch_labels = None
depends_on = None
# Adds a trigger that only fills NULL columns; previous releases neither read nor write them.
backward_compatible = True

_FUNCTION = "kb_documents_fill_embedding_space"


def upgrade() -> None:
    op.execute(
        f"""
        CREATE OR REPLACE FUNCTION {_FUNCTION}() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.embedding_model IS NULL THEN
                SELECT k.config->>'embedding_model' INTO NEW.embedding_model
                FROM knowledge_bases AS k WHERE k.id = NEW.kb_id;
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(f"DROP TRIGGER IF EXISTS {_FUNCTION} ON kb_documents")
    op.execute(
        f"CREATE TRIGGER {_FUNCTION} BEFORE INSERT OR UPDATE ON kb_documents "
        f"FOR EACH ROW EXECUTE FUNCTION {_FUNCTION}()"
    )


def downgrade() -> None:
    op.execute(f"DROP TRIGGER IF EXISTS {_FUNCTION} ON kb_documents")
    op.execute(f"DROP FUNCTION IF EXISTS {_FUNCTION}()")
