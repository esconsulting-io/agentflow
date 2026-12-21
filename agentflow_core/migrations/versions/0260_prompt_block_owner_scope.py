"""Persist custom prompt-block creation scope; legacy rows remain tenant-wide."""

from alembic import op

revision = "0260_prompt_block_owner_scope"
down_revision = "0259_skill_frontmatter_merge"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute("ALTER TABLE prompt_blocks ADD COLUMN IF NOT EXISTS owner_scope JSONB")
    op.execute("""
        DO $$ BEGIN
        ALTER TABLE prompt_blocks ADD CONSTRAINT ck_prompt_blocks_owner_scope
        CHECK (owner_scope IS NULL OR (
            jsonb_typeof(owner_scope) = 'object'
            AND owner_scope ?& ARRAY['provider', 'scope_type', 'scope_id']
            AND jsonb_typeof(owner_scope->'provider') = 'string'
            AND jsonb_typeof(owner_scope->'scope_type') = 'string'
            AND jsonb_typeof(owner_scope->'scope_id') = 'string'
            AND length(owner_scope->>'provider') > 0
            AND length(owner_scope->>'scope_id') > 0
        ));
        EXCEPTION WHEN duplicate_object THEN NULL;
        END $$;
    """)


def downgrade() -> None:
    # Keep ownership on rollback: dropping it would broaden visibility.
    pass
