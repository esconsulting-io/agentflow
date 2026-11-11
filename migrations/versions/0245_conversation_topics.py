"""Once-only conversation topics and helper selection; no historical LLM work."""

from alembic import op

revision = "0245_conversation_topics"
down_revision = "0244_maintenance_claim_scope_partition"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    statements = """
        CREATE TABLE conversation_topic_settings (
            singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
            enabled boolean NOT NULL DEFAULT false,
            cadence text NOT NULL DEFAULT 'daily' CHECK (cadence IN ('daily', 'weekly')),
            allow_creation boolean NOT NULL DEFAULT true,
            max_topics integer NOT NULL DEFAULT 30 CHECK (max_topics BETWEEN 1 AND 100),
            revision bigint NOT NULL DEFAULT 0,
            last_run_at timestamptz,
            last_error text,
            last_result jsonb NOT NULL DEFAULT '{}'
        );
        INSERT INTO conversation_topic_settings DEFAULT VALUES;
        CREATE TABLE conversation_topics (
            id text PRIMARY KEY,
            name text NOT NULL UNIQUE CHECK (length(name) BETWEEN 1 AND 80),
            description text NOT NULL CHECK (length(description) BETWEEN 1 AND 500),
            active boolean NOT NULL DEFAULT true,
            source text NOT NULL CHECK (source IN ('system', 'admin', 'model')),
            CHECK (id <> 'other' OR (name = 'Other' AND active AND source = 'system'))
        );
        INSERT INTO conversation_topics VALUES (
            'other', 'Other', 'No available topic fits and new topic creation is unavailable.', true, 'system'
        );
        CREATE TABLE conversation_topic_progress (
            conversation_id varchar(255) PRIMARY KEY REFERENCES conversations(id) ON DELETE CASCADE,
            status text NOT NULL CHECK (status IN (
                'claimed', 'dispatching', 'succeeded', 'retry', 'failed', 'too_large')),
            claim_token uuid NOT NULL,
            failure_streak integer NOT NULL DEFAULT 0 CHECK (failure_streak >= 0),
            retry_not_before timestamptz,
            updated_at timestamptz NOT NULL DEFAULT now(),
            source_digest text,
            source_ids jsonb,
            model text,
            catalog_revision bigint,
            prompt_version integer NOT NULL DEFAULT 1,
            error text
        );
        CREATE INDEX conversation_topic_retry_idx ON conversation_topic_progress (retry_not_before, updated_at)
            WHERE status = 'retry';
        CREATE TABLE conversation_topic_assignments (
            conversation_id varchar(255) NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
            topic_id text NOT NULL REFERENCES conversation_topics(id),
            PRIMARY KEY (conversation_id, topic_id)
        );
        UPDATE tenant_config SET llm_helper_models = llm_helper_models ||
             '{"conversation_topics":"openai/gpt-5.4-mini"}'::jsonb;
        ALTER TABLE tenant_config ALTER COLUMN llm_helper_models SET DEFAULT
            '{"autocomplete":"openai/gpt-5.4-mini","conversation_title":"openai/gpt-5.4-mini","follow_up_suggestions":"openai/gpt-5.4-mini","welcome_intro":"openai/gpt-5.4-mini","conversation_topics":"openai/gpt-5.4-mini"}'::jsonb;
    """
    for statement in statements.split(";"):
        if statement.strip():
            op.execute(statement)


def downgrade() -> None:
    # Dispatch markers and assignments are the evidence that paid classification
    # happened; refuse to drop them. With neither present, nothing paid is lost.
    bind = op.get_bind()
    evidence = bind.exec_driver_sql(
        "SELECT EXISTS (SELECT 1 FROM conversation_topic_progress)"
        " OR EXISTS (SELECT 1 FROM conversation_topic_assignments)"
    ).scalar()
    if evidence:
        raise RuntimeError("Disable conversation tagging instead of dropping its paid-work completion evidence.")
    statements = """
        DROP TABLE conversation_topic_assignments;
        DROP TABLE conversation_topic_progress;
        DROP TABLE conversation_topics;
        DROP TABLE conversation_topic_settings;
        UPDATE tenant_config SET llm_helper_models = llm_helper_models - 'conversation_topics';
        ALTER TABLE tenant_config ALTER COLUMN llm_helper_models SET DEFAULT
            '{"autocomplete":"openai/gpt-5.4-mini","conversation_title":"openai/gpt-5.4-mini","follow_up_suggestions":"openai/gpt-5.4-mini","welcome_intro":"openai/gpt-5.4-mini"}'::jsonb;
    """
    for statement in statements.split(";"):
        if statement.strip():
            op.execute(statement)
