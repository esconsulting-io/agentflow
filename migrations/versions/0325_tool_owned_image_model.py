"""Move the image-model choice from agents to the tenant tool setting.

A single existing choice is preserved. Conflicting choices require an explicit
admin decision rather than silently changing which provider receives requests.
"""

from alembic import op
import sqlalchemy as sa

revision = "0325_tool_owned_image_model"
down_revision = "0324_skill_required_skills"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    connection = op.get_bind()
    choices = (
        connection.execute(
            sa.text("SELECT DISTINCT image_generation_model FROM agents WHERE image_generation_model IS NOT NULL")
        )
        .scalars()
        .all()
    )
    defaults = (
        connection.execute(
            sa.text(
                "SELECT DISTINCT default_image_generation_model FROM tenant_config "
                "WHERE default_image_generation_model IS NOT NULL"
            )
        )
        .scalars()
        .all()
    )
    if len(set(choices) | set(defaults)) > 1:
        raise RuntimeError(
            "Conflicting image-model choices: select one tenant default and clear agent overrides before migrating."
        )
    if choices and not defaults:
        connection.execute(
            sa.text(
                "INSERT INTO tenant_config (id, default_image_generation_model) "
                "VALUES ('00000000-0000-0000-0000-000000000001', :model) "
                "ON CONFLICT (id) DO UPDATE SET "
                "default_image_generation_model = EXCLUDED.default_image_generation_model"
            ),
            {"model": choices[0]},
        )
    op.drop_column("agents", "image_generation_model")


def downgrade() -> None:
    # The tenant choice remains authoritative; no per-agent overrides are recreated.
    op.add_column("agents", sa.Column("image_generation_model", sa.String(255), nullable=True))
