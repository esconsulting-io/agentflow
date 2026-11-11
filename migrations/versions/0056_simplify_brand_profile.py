"""Drastic simplification of ``brand_profile``.

The original brand-profile schema (migration 0055) modeled an exhaustive style
guide — voice descriptors, style guide base, contractions toggle, Oxford comma
toggle, pronoun preferences, heading case, custom guardrails, fonts,
photography style. In practice the brand skill only needs a handful of facts
to do its job: who the company is, what they do, and the colors they use.

This migration drops every editorial / typography / photography / guardrail
column and renames ``mission`` → ``overview`` (widening it to ``TEXT`` so a
generated 2-3 paragraph company profile fits without truncation). The skill
template + LLM extractor are simplified in lockstep so the few-fields surface
is consistent end-to-end.

Surviving columns: ``company_name``, ``overview``, ``primary_colors``,
``accent_colors``, plus the audit columns. ``tenant_config`` brand-asset URLs
are unchanged.
"""

from alembic import op
import sqlalchemy as sa

revision = "0056_simplify_brand_profile"
down_revision = "0055_add_brand_profile_and_tenant_assets"
branch_labels = None
depends_on = None
backward_compatible = False


_DROPPED_COLUMNS = (
    "tagline",
    "industry",
    "boilerplate",
    "voice_descriptors",
    "style_guide_base",
    "use_contractions",
    "use_oxford_comma",
    "pronoun_default",
    "pronoun_custom",
    "heading_case",
    "critical_donts",
    "heading_font",
    "label_font",
    "photography_style",
)


def upgrade() -> None:
    op.alter_column(
        "brand_profile",
        "mission",
        new_column_name="overview",
        existing_type=sa.String(2000),
        type_=sa.Text(),
        existing_nullable=True,
    )
    for column in _DROPPED_COLUMNS:
        op.drop_column("brand_profile", column)


def downgrade() -> None:
    from sqlalchemy.dialects import postgresql

    op.add_column("brand_profile", sa.Column("photography_style", sa.String(40), nullable=True))
    op.add_column("brand_profile", sa.Column("label_font", sa.String(120), nullable=True))
    op.add_column("brand_profile", sa.Column("heading_font", sa.String(120), nullable=True))
    op.add_column(
        "brand_profile",
        sa.Column("critical_donts", postgresql.JSONB(), nullable=False, server_default="[]"),
    )
    op.add_column("brand_profile", sa.Column("heading_case", sa.String(20), nullable=True))
    op.add_column("brand_profile", sa.Column("pronoun_custom", sa.String(120), nullable=True))
    op.add_column("brand_profile", sa.Column("pronoun_default", sa.String(40), nullable=True))
    op.add_column("brand_profile", sa.Column("use_oxford_comma", sa.Boolean(), nullable=True))
    op.add_column("brand_profile", sa.Column("use_contractions", sa.Boolean(), nullable=True))
    op.add_column("brand_profile", sa.Column("style_guide_base", sa.String(20), nullable=True))
    op.add_column(
        "brand_profile",
        sa.Column("voice_descriptors", postgresql.JSONB(), nullable=False, server_default="[]"),
    )
    op.add_column("brand_profile", sa.Column("boilerplate", sa.String(4000), nullable=True))
    op.add_column("brand_profile", sa.Column("industry", sa.String(120), nullable=True))
    op.add_column("brand_profile", sa.Column("tagline", sa.String(500), nullable=True))
    op.alter_column(
        "brand_profile",
        "overview",
        new_column_name="mission",
        existing_type=sa.Text(),
        type_=sa.String(2000),
        existing_nullable=True,
    )
