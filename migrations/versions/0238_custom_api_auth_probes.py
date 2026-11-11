"""Add custom API authentication choices and saved connection probes.

Revision ID: 0238_custom_api_auth_probes
Revises: 0237_non_dispatch_retirement
"""

from alembic import op
import sqlalchemy as sa

revision = "0238_custom_api_auth_probes"
down_revision = "0237_non_dispatch_retirement"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.add_column("custom_api_integrations", sa.Column("auth_query_param", sa.String(128), nullable=True))
    op.add_column(
        "custom_api_integrations", sa.Column("test_method", sa.String(8), nullable=False, server_default="GET")
    )
    op.add_column("custom_api_integrations", sa.Column("test_path", sa.Text(), nullable=True))
    op.drop_constraint("check_custom_api_auth_type", "custom_api_integrations", type_="check")
    op.drop_constraint("check_custom_api_auth_header", "custom_api_integrations", type_="check")
    op.create_check_constraint(
        "check_custom_api_auth_type",
        "custom_api_integrations",
        "auth_type IN ('api_key', 'bearer', 'api_key_query', 'none')",
    )
    op.create_check_constraint(
        "check_custom_api_auth_header",
        "custom_api_integrations",
        "(auth_type IN ('none', 'api_key_query') AND auth_header_name IS NULL) OR (auth_type = "
        "'bearer' AND auth_header_name IS NOT NULL AND auth_header_name = 'Authorization') OR "
        "(auth_type = 'api_key' AND auth_header_name IS NOT NULL AND btrim(auth_header_name) <> '')",
    )
    op.create_check_constraint(
        "check_custom_api_auth_query",
        "custom_api_integrations",
        "(auth_type = 'api_key_query' AND auth_query_param IS NOT NULL AND btrim(auth_query_param) "
        "<> '') OR (auth_type <> 'api_key_query' AND auth_query_param IS NULL)",
    )
    op.create_check_constraint(
        "check_custom_api_test_method", "custom_api_integrations", "test_method IN ('GET', 'HEAD')"
    )


def downgrade() -> None:
    # Never silently discard a live query/Bearer configuration or saved probe.
    count = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT count(*) FROM custom_api_integrations WHERE auth_type IN ('bearer', "
                "'api_key_query') OR test_path IS NOT NULL"
            )
        )
        .scalar_one()
    )
    if count:
        raise RuntimeError("Remove custom API probe and new authentication configurations before downgrading")
    for name in ("auth_type", "auth_header", "auth_query", "test_method"):
        op.drop_constraint(f"check_custom_api_{name}", "custom_api_integrations", type_="check")
    op.create_check_constraint(
        "check_custom_api_auth_type", "custom_api_integrations", "auth_type IN ('api_key', 'none')"
    )
    op.create_check_constraint(
        "check_custom_api_auth_header",
        "custom_api_integrations",
        "(auth_type = 'none' AND auth_header_name IS NULL) OR (auth_type = 'api_key' AND "
        "auth_header_name IS NOT NULL AND btrim(auth_header_name) <> '')",
    )
    for name in ("test_path", "test_method", "auth_query_param"):
        op.drop_column("custom_api_integrations", name)
