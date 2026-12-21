"""Retire legacy snowflake_query_result artifact type."""

from alembic import op

revision = "0060_retire_snowflake_query_result_artifact"
down_revision = "0059_agent_voice_style_defaults"
branch_labels = None
depends_on = None
backward_compatible = False


OLD_TYPE = "snowflake_query_result"
NEW_TYPE = "warehouse_query_result"


def upgrade() -> None:
    # Runtime instances and persisted assistant text share the same payload
    # shape after the rename; only the type discriminator changed.
    op.execute(
        f"""
        UPDATE artifact_instances
        SET artifact_type = '{NEW_TYPE}'
        WHERE artifact_type = '{OLD_TYPE}'
        """
    )
    op.execute(
        f"""
        UPDATE conversation_parts
        SET content = replace(content, '[artifact:{OLD_TYPE}:', '[artifact:{NEW_TYPE}:')
        WHERE content LIKE '%[artifact:{OLD_TYPE}:%'
        """
    )
    op.execute(
        f"""
        UPDATE conversation_parts
        SET content = replace(content, '<{OLD_TYPE}', '<{NEW_TYPE}')
        WHERE content LIKE '%<{OLD_TYPE}%'
        """
    )
    op.execute(
        f"""
        UPDATE conversation_parts
        SET content = replace(content, '</{OLD_TYPE}>', '</{NEW_TYPE}>')
        WHERE content LIKE '%</{OLD_TYPE}>%'
        """
    )

    # Keep the old catalog row around for referential integrity, but make it
    # invisible to /artifacts/types and available_artifacts so new turns do not
    # teach the model to emit a renderer-less legacy tag.
    op.execute(
        f"""
        UPDATE artifacts
        SET is_active = false,
            updated_at = CURRENT_TIMESTAMP
        WHERE name = '{OLD_TYPE}'
        """
    )


def downgrade() -> None:
    op.execute(
        f"""
        UPDATE artifacts
        SET is_active = true,
            updated_at = CURRENT_TIMESTAMP
        WHERE name = '{OLD_TYPE}'
        """
    )
    op.execute(
        f"""
        UPDATE artifact_instances
        SET artifact_type = '{OLD_TYPE}'
        WHERE artifact_type = '{NEW_TYPE}'
        """
    )
    op.execute(
        f"""
        UPDATE conversation_parts
        SET content = replace(content, '[artifact:{NEW_TYPE}:', '[artifact:{OLD_TYPE}:')
        WHERE content LIKE '%[artifact:{NEW_TYPE}:%'
        """
    )
    op.execute(
        f"""
        UPDATE conversation_parts
        SET content = replace(content, '<{NEW_TYPE}', '<{OLD_TYPE}')
        WHERE content LIKE '%<{NEW_TYPE}%'
        """
    )
    op.execute(
        f"""
        UPDATE conversation_parts
        SET content = replace(content, '</{NEW_TYPE}>', '</{OLD_TYPE}>')
        WHERE content LIKE '%</{NEW_TYPE}>%'
        """
    )
