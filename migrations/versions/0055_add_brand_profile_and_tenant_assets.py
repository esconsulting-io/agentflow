"""Brand profile (singleton) + tenant brand-asset URLs.

Adds a per-tenant ``brand_profile`` singleton table that holds the structured
fields (company name, voice, colors, fonts, etc.) consumed by the templated
``brand`` skill at bootstrap render time, and four brand-asset URL columns on
``tenant_config`` (website + favicon + logo + icon) so the same tenant URL can
be reused by KB ``customer_website`` binding and any future tenant feature.

Shape notes:

- ``brand_profile.id`` is a single fixed UUID seeded at migration time so
  every tenant DB has exactly one row. Accessors upsert by this id rather
  than inserting a second row, mirroring the ``tenant_config`` pattern from
  migration 0030.
- All scalar text fields are nullable — a tenant that hasn't filled in a
  field renders the brand skill with a placeholder default. JSONB array
  fields default to ``[]``.
- ``tenant_config`` brand-asset columns are added in the same migration so
  the brand-skill bootstrap can read them in a single tenant-config fetch.
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0055_add_brand_profile_and_tenant_assets"
# Linearize on top of 0054_skill_tags after the dev merge — both this and
# 0054 originally chained off 0053, creating a multi-head fork. Reparenting
# to 0054 collapses the fork without needing a merge migration.
down_revision = "0054_skill_tags"
branch_labels = None
depends_on = None


# Fixed id for the brand_profile singleton row. Seeded once and hardcoded so
# accessors never have to insert-on-read. Distinct from the tenant_config
# singleton (id ending in 0001).
BRAND_PROFILE_SINGLETON_ID = "00000000-0000-0000-0000-000000000002"


def upgrade() -> None:
    op.add_column("tenant_config", sa.Column("website_url", sa.String(2048), nullable=True))
    op.add_column("tenant_config", sa.Column("favicon_url", sa.String(2048), nullable=True))
    op.add_column("tenant_config", sa.Column("logo_url", sa.String(2048), nullable=True))
    op.add_column("tenant_config", sa.Column("icon_url", sa.String(2048), nullable=True))

    op.create_table(
        "brand_profile",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        # Identity & narrative
        sa.Column("company_name", sa.String(255), nullable=True),
        sa.Column("tagline", sa.String(500), nullable=True),
        sa.Column("mission", sa.String(2000), nullable=True),
        sa.Column("industry", sa.String(120), nullable=True),
        sa.Column("boilerplate", sa.String(4000), nullable=True),
        # Editorial voice
        sa.Column("voice_descriptors", postgresql.JSONB(), nullable=False, server_default="[]"),
        sa.Column("style_guide_base", sa.String(20), nullable=True),
        sa.Column("use_contractions", sa.Boolean(), nullable=True),
        sa.Column("use_oxford_comma", sa.Boolean(), nullable=True),
        sa.Column("pronoun_default", sa.String(40), nullable=True),
        sa.Column("pronoun_custom", sa.String(120), nullable=True),
        sa.Column("heading_case", sa.String(20), nullable=True),
        # Guardrails
        sa.Column("critical_donts", postgresql.JSONB(), nullable=False, server_default="[]"),
        # Visual
        sa.Column("primary_colors", postgresql.JSONB(), nullable=False, server_default="[]"),
        sa.Column("accent_colors", postgresql.JSONB(), nullable=False, server_default="[]"),
        sa.Column("heading_font", sa.String(120), nullable=True),
        sa.Column("label_font", sa.String(120), nullable=True),
        sa.Column("photography_style", sa.String(40), nullable=True),
        # Audit
        sa.Column("updated_by_user_id", sa.String(255), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )

    # Seed the singleton row so accessors never have to insert-on-read.
    # Cast to UUID because the default bind inference picks VARCHAR, which
    # fails against a UUID column under psycopg (DatatypeMismatch).
    op.execute(
        sa.text("INSERT INTO brand_profile (id) VALUES (CAST(:id AS UUID)) ON CONFLICT (id) DO NOTHING").bindparams(
            id=BRAND_PROFILE_SINGLETON_ID
        )
    )


def downgrade() -> None:
    op.drop_table("brand_profile")
    op.drop_column("tenant_config", "icon_url")
    op.drop_column("tenant_config", "logo_url")
    op.drop_column("tenant_config", "favicon_url")
    op.drop_column("tenant_config", "website_url")
