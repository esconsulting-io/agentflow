"""Add website enrichment fields to brand_profile.

Stores web signals that are extracted alongside the core brand profile:
official social links, high-signal company links, a hero image candidate,
and CSS-derived design tokens.
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0058_brand_profile_web_enrichment"
down_revision = "0057_brand_profile_richer_schema"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.add_column(
        "brand_profile",
        sa.Column("social_links", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
    )
    op.add_column(
        "brand_profile",
        sa.Column("company_links", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
    )
    op.add_column("brand_profile", sa.Column("hero_image_url", sa.String(length=2048), nullable=True))
    op.add_column(
        "brand_profile",
        sa.Column(
            "design_tokens",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("""'{"radius_px":[],"spacing_px":[],"shadow_tokens":[]}'::jsonb"""),
        ),
    )


def downgrade() -> None:
    op.drop_column("brand_profile", "design_tokens")
    op.drop_column("brand_profile", "hero_image_url")
    op.drop_column("brand_profile", "company_links")
    op.drop_column("brand_profile", "social_links")
