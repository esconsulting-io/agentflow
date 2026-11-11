"""Richer brand-profile schema for the redesigned Brand settings page.

The previous schema (migration 0056) collapsed the visual identity to two
flat color arrays — ``primary_colors`` and ``accent_colors``. The redesigned
Brand profile UI exposes a richer style-guide surface (role-classified
colors, color blends/gradients, color usage rules, typography roles, and a
per-level type hierarchy), so the storage shape has to grow accordingly.

The five new JSONB columns mirror the Pydantic models in
``framework.services.website_to_brand`` and are rendered into the brand
skill template by ``framework.services.brand_template_renderer``.

AgentFlow is not yet in production; existing dev rows repopulate via the
regenerate-from-website flow. The upgrade therefore drops the old columns
outright instead of attempting an in-place migration.
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0057_brand_profile_richer_schema"
down_revision = "0056_simplify_brand_profile"
branch_labels = None
depends_on = None
backward_compatible = False


_NEW_JSONB_COLUMNS = (
    "colors",
    "color_blends",
    "color_usage_rules",
    "typography",
    "hierarchy",
)


def upgrade() -> None:
    op.drop_column("brand_profile", "primary_colors")
    op.drop_column("brand_profile", "accent_colors")
    for column in _NEW_JSONB_COLUMNS:
        op.add_column(
            "brand_profile",
            sa.Column(column, postgresql.JSONB(), nullable=False, server_default="[]"),
        )


def downgrade() -> None:
    for column in reversed(_NEW_JSONB_COLUMNS):
        op.drop_column("brand_profile", column)
    op.add_column(
        "brand_profile",
        sa.Column("accent_colors", postgresql.JSONB(), nullable=False, server_default="[]"),
    )
    op.add_column(
        "brand_profile",
        sa.Column("primary_colors", postgresql.JSONB(), nullable=False, server_default="[]"),
    )
