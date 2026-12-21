"""Add opt-in language-aware KB keyword indexes without rewriting English chunks."""

from alembic import op

revision = "0420_kb_text_search_configuration"
down_revision = "0419_eval_request_receipts"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.execute(
        "ALTER TABLE kb_documents ADD COLUMN text_search_config regconfig "
        "NOT NULL DEFAULT 'pg_catalog.english'::regconfig"
    )
    op.execute("""
        CREATE FUNCTION kb_effective_text_search_config(config jsonb) RETURNS regconfig LANGUAGE plpgsql STABLE AS $$
        BEGIN
            IF config ? 'text_search_config' THEN
                IF jsonb_typeof(config->'text_search_config') <> 'string'
                   OR config->>'text_search_config' !~ '^[a-z]+$' THEN
                    RAISE EXCEPTION 'Invalid KB text search configuration' USING ERRCODE='23514';
                END IF;
                RETURN ('pg_catalog.' || (config->>'text_search_config'))::regconfig;
            END IF;
            RETURN 'pg_catalog.english'::regconfig;
        END $$
    """)
    op.execute("""
        CREATE FUNCTION set_kb_document_text_search_config() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE selected jsonb;
        BEGIN
            -- Same parent-before-child order as the source publication/configuration writers.
            SELECT config INTO STRICT selected FROM knowledge_bases WHERE id=NEW.kb_id FOR SHARE;
            NEW.text_search_config := kb_effective_text_search_config(selected);
            RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER kb_document_text_search_config BEFORE INSERT ON kb_documents
        FOR EACH ROW EXECUTE FUNCTION set_kb_document_text_search_config()
    """)
    op.execute("""
        CREATE FUNCTION update_kb_text_search_config() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE selected regconfig;
        BEGIN
            selected := kb_effective_text_search_config(NEW.config);
            UPDATE kb_documents SET text_search_config=selected
            WHERE kb_id=NEW.id AND text_search_config IS DISTINCT FROM selected;
            RETURN NULL;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER kb_text_search_config_changed AFTER UPDATE OF config ON knowledge_bases
        FOR EACH ROW WHEN (COALESCE(OLD.config->>'text_search_config','english')
                          IS DISTINCT FROM COALESCE(NEW.config->>'text_search_config','english'))
        EXECUTE FUNCTION update_kb_text_search_config()
    """)
    # This new key was not accepted by the previous strict config contract. Refuse
    # preconfigured non-English state instead of silently indexing it as English.
    op.execute("""
        DO $$ BEGIN
            IF EXISTS(SELECT FROM knowledge_bases WHERE config ? 'text_search_config'
                      AND config->'text_search_config' IS DISTINCT FROM '"english"'::jsonb) THEN
                RAISE EXCEPTION 'Apply language settings only after the KB text search migration';
            END IF;
        END $$
    """)
    with op.get_context().autocommit_block():
        op.execute("""
            CREATE INDEX CONCURRENTLY idx_kb_documents_language_fts
            ON kb_documents USING gin(to_tsvector(text_search_config,content))
            WHERE text_search_config <> 'pg_catalog.english'::regconfig
        """)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS(SELECT FROM knowledge_bases WHERE config ? 'text_search_config') THEN
                RAISE EXCEPTION 'Restore English keyword settings before downgrading KB text search';
            END IF;
        END $$
    """)
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS idx_kb_documents_language_fts")
    op.execute("DROP TRIGGER kb_text_search_config_changed ON knowledge_bases")
    op.execute("DROP TRIGGER kb_document_text_search_config ON kb_documents")
    op.execute("DROP FUNCTION update_kb_text_search_config()")
    op.execute("DROP FUNCTION set_kb_document_text_search_config()")
    op.execute("DROP FUNCTION kb_effective_text_search_config(jsonb)")
    op.execute("ALTER TABLE kb_documents DROP COLUMN text_search_config")
