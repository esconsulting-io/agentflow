"""Move configured image generation off GPT Image 1.5, shut down on December 1, 2026.

Preserve explicit selections and denials, BYO allowlists and tool model locks. Unset defaults and historical
images/usage remain unchanged. The previous release cannot dispatch the replacement, so this requires maintenance.
Downgrade deliberately keeps choices: restoring a shut-down model would break generation again.
"""

from alembic import op
import sqlalchemy as sa

revision = "0446_retire_gpt_image_15"
down_revision = "0445_financial_projection_queue"
branch_labels = None
depends_on = None
backward_compatible = False

_OLD = "openai/gpt-image-1.5"
_NEW = "openai/gpt-image-2.6-flare"


def upgrade() -> None:
    connection = op.get_bind()
    params = {"old": _OLD, "new": _NEW}
    connection.execute(
        sa.text(
            "UPDATE tenant_config SET default_image_generation_model=:new WHERE default_image_generation_model=:old"
        ),
        params,
    )
    for table, column in (
        ("tenant_config", "llm_enabled_models"),
        ("tenant_config", "llm_disabled_models"),
        ("llm_configurations", "allowed_models"),
    ):
        connection.execute(
            sa.text(f"""UPDATE {table} SET {column} = (
                SELECT jsonb_agg(model ORDER BY first_position) FROM (
                    SELECT CASE WHEN value=:old THEN :new ELSE value END AS model, min(position) AS first_position
                    FROM jsonb_array_elements_text({column}) WITH ORDINALITY AS items(value, position)
                    GROUP BY CASE WHEN value=:old THEN :new ELSE value END
                ) AS replaced
            ) WHERE {column} ? :old"""),
            params,
        )
    connection.execute(
        sa.text("""UPDATE tools SET configuration=jsonb_set(configuration, '{locked_arguments}', (
            SELECT jsonb_object_agg(key, CASE WHEN value=to_jsonb(CAST(:old AS text))
                THEN to_jsonb(CAST(:new AS text)) ELSE value END)
            FROM jsonb_each(configuration->'locked_arguments')
        )) WHERE EXISTS (
            SELECT 1 FROM jsonb_each(configuration->'locked_arguments')
            WHERE value=to_jsonb(CAST(:old AS text))
        )"""),
        params,
    )


def downgrade() -> None:
    """Keep mutable settings on the available model rather than resurrecting a retired route."""
