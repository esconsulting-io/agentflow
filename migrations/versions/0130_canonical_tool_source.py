"""Replace overlapping tool classifications with canonical source.

Revision ID: 0130_canonical_tool_source
Revises: 0129_mark_website_kbs_for_html_reindex
Create Date: 2026-07-13
"""

from alembic import op
import sqlalchemy as sa

revision = "0130_canonical_tool_source"
down_revision = "0129_mark_website_kbs_for_html_reindex"
branch_labels = None
depends_on = None
backward_compatible = False

_SOURCE_CHECK = "source IN ('system', 'mcp_server', 'toolkit', 'custom')"


def upgrade() -> None:
    op.add_column("tools", sa.Column("source", sa.String(length=32), nullable=True))
    op.execute(
        """
        UPDATE tools
        SET source = CASE
            WHEN is_system_tool = true THEN 'system'
            WHEN tool_type = 'mcp' THEN 'mcp_server'
            WHEN tool_type = 'customer_toolkit'
              OR (
                  jsonb_typeof(extra_metadata) = 'object'
                  AND extra_metadata->>'origin' = 'customer_toolkit'
              ) THEN 'toolkit'
            ELSE 'custom'
        END
        """
    )
    op.alter_column("tools", "source", nullable=False)
    op.create_check_constraint("check_tools_source", "tools", _SOURCE_CHECK)
    op.create_index("idx_tools_source", "tools", ["source"])

    # Older toolkit rows may still use the manifest-era toolkit_* metadata
    # names. Move them to the module contract once so runtime code has exactly
    # one persisted shape. Canonical values win if both forms are present.
    op.execute(
        """
        UPDATE tools
        SET extra_metadata = (
                COALESCE(extra_metadata, '{}'::jsonb)
                || CASE
                    WHEN NOT (COALESCE(extra_metadata, '{}'::jsonb) ? 'module_name')
                     AND COALESCE(extra_metadata, '{}'::jsonb) ? 'toolkit_id'
                    THEN jsonb_build_object('module_name', extra_metadata->'toolkit_id')
                    ELSE '{}'::jsonb
                END
                || CASE
                    WHEN NOT (COALESCE(extra_metadata, '{}'::jsonb) ? 'module_sha256')
                     AND COALESCE(extra_metadata, '{}'::jsonb) ? 'toolkit_sha256'
                    THEN jsonb_build_object('module_sha256', extra_metadata->'toolkit_sha256')
                    ELSE '{}'::jsonb
                END
                || CASE
                    WHEN NOT (COALESCE(extra_metadata, '{}'::jsonb) ? 'module_s3_key')
                     AND COALESCE(extra_metadata, '{}'::jsonb) ? 'toolkit_s3_key'
                    THEN jsonb_build_object('module_s3_key', extra_metadata->'toolkit_s3_key')
                    ELSE '{}'::jsonb
                END
            ) - 'toolkit_id' - 'toolkit_sha256' - 'toolkit_s3_key'
        WHERE source = 'toolkit'
          AND jsonb_typeof(COALESCE(extra_metadata, '{}'::jsonb)) = 'object'
          AND extra_metadata ?| ARRAY['toolkit_id', 'toolkit_sha256', 'toolkit_s3_key']
        """
    )

    op.execute(
        """
        UPDATE tools
        SET configuration = CASE
                WHEN jsonb_typeof(configuration) = 'object' AND configuration ? 'source_type'
                THEN (configuration - 'source_type')
                    || jsonb_build_object('timeline_source', configuration->'source_type')
                ELSE configuration
            END,
            extra_metadata = CASE
                WHEN jsonb_typeof(extra_metadata) = 'object' THEN extra_metadata - 'origin'
                ELSE extra_metadata
            END
        WHERE (jsonb_typeof(configuration) = 'object' AND configuration ? 'source_type')
           OR extra_metadata ? 'origin'
        """
    )

    op.drop_index("idx_tools_system_tool", table_name="tools")
    op.drop_index("idx_tools_tool_type", table_name="tools")
    op.drop_column("tools", "is_system_tool")
    op.drop_column("tools", "tool_type")


def downgrade() -> None:
    op.add_column(
        "tools",
        sa.Column("tool_type", sa.String(length=50), nullable=False, server_default="custom"),
    )
    op.add_column(
        "tools",
        sa.Column("is_system_tool", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.execute(
        """
        UPDATE tools
        SET is_system_tool = (source = 'system'),
            tool_type = CASE source
                WHEN 'mcp_server' THEN 'mcp'
                WHEN 'toolkit' THEN 'customer_toolkit'
                ELSE 'custom'
            END,
            configuration = CASE
                WHEN jsonb_typeof(configuration) = 'object' AND configuration ? 'timeline_source'
                THEN (configuration - 'timeline_source')
                    || jsonb_build_object('source_type', configuration->'timeline_source')
                ELSE configuration
            END,
            extra_metadata = CASE
                WHEN source = 'toolkit'
                THEN (
                    COALESCE(extra_metadata, '{}'::jsonb)
                    || jsonb_strip_nulls(jsonb_build_object(
                        'origin', 'customer_toolkit',
                        'toolkit_id', extra_metadata->'module_name',
                        'toolkit_sha256', extra_metadata->'module_sha256',
                        'toolkit_s3_key', extra_metadata->'module_s3_key'
                    ))
                ) - 'module_name' - 'module_sha256' - 'module_s3_key'
                ELSE extra_metadata
            END
        """
    )
    op.create_index("idx_tools_tool_type", "tools", ["tool_type"])
    op.create_index("idx_tools_system_tool", "tools", ["is_system_tool"])
    op.drop_index("idx_tools_source", table_name="tools")
    op.drop_constraint("check_tools_source", "tools", type_="check")
    op.drop_column("tools", "source")
