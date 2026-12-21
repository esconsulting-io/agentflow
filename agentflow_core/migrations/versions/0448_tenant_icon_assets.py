"""Tenant icon pixels and transactionally protected resource references."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0448_tenant_icon_assets"
down_revision = "0447_evaluation_run_names"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.create_table(
        "icon_assets",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("png", sa.LargeBinary(), nullable=False),
        sa.CheckConstraint("octet_length(png) BETWEEN 1 AND 262144", name="icon_asset_png_size"),
    )
    op.create_table(
        "icon_asset_references",
        sa.Column("resource_type", sa.String(32), primary_key=True),
        sa.Column("resource_id", sa.Text(), primary_key=True),
        sa.Column("asset_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.ForeignKeyConstraint(["asset_id"], ["icon_assets.id"], name="fk_icon_asset_reference", ondelete="RESTRICT"),
    )
    op.create_index("ix_icon_asset_references_asset", "icon_asset_references", ["asset_id"])
    # The FK locks the referenced asset during assignment, so concurrent deletion cannot orphan an icon.
    op.execute("""
        CREATE FUNCTION sync_icon_asset_references() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE payload jsonb; selected text; candidates text[]; resource_key text;
        BEGIN
            IF TG_OP = 'DELETE' THEN
                IF TG_TABLE_NAME = 'agent_definition_versions' THEN
                    resource_key := OLD.agent_id || ':' || OLD.revision::text;
                ELSIF TG_TABLE_NAME = 'tool_definition_versions' THEN
                    resource_key := OLD.tool_id::text || ':' || OLD.revision::text;
                ELSE
                    resource_key := OLD.id::text;
                END IF;
                DELETE FROM icon_asset_references WHERE resource_type = TG_TABLE_NAME AND resource_id = resource_key;
                RETURN OLD;
            END IF;
            -- Read only icon-bearing fields: unrelated JSON columns can legally contain values JSONB rejects.
            IF TG_TABLE_NAME = 'agent_definition_versions' THEN
                resource_key := NEW.agent_id || ':' || NEW.revision::text;
                payload := NEW.document;
            ELSIF TG_TABLE_NAME = 'tool_definition_versions' THEN
                resource_key := NEW.tool_id::text || ':' || NEW.revision::text;
                payload := NEW.document->'configuration';
            ELSE
                resource_key := NEW.id::text;
                IF TG_TABLE_NAME = 'agents' THEN
                    payload := jsonb_build_object('icon', NEW.icon, 'prompt_chips', NEW.prompt_chips);
                ELSIF TG_TABLE_NAME = 'tools' THEN
                    payload := NEW.configuration;
                ELSIF TG_TABLE_NAME = 'knowledge_bases' THEN
                    payload := NEW.config;
                ELSIF TG_TABLE_NAME = 'conversation_parts' THEN
                    IF TG_OP = 'UPDATE' AND OLD.display_metadata IS NOT DISTINCT FROM NEW.display_metadata THEN
                        RETURN NEW;
                    END IF;
                    payload := NEW.display_metadata;
                ELSE
                    payload := jsonb_build_object('icon', NEW.icon);
                END IF;
            END IF;
            candidates := ARRAY[payload->>'icon'];
            IF TG_TABLE_NAME IN ('agents', 'agent_definition_versions') THEN
                SELECT candidates || coalesce(array_agg(chip->>'icon'), ARRAY[]::text[]) INTO candidates
                FROM jsonb_array_elements(coalesce(nullif(payload->'prompt_chips', 'null'::jsonb), '[]'::jsonb)) chip;
            END IF;
            DELETE FROM icon_asset_references WHERE resource_type = TG_TABLE_NAME AND resource_id = resource_key;
            FOR selected IN SELECT DISTINCT unnest(candidates) LOOP
                IF selected ~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$' THEN
                    INSERT INTO icon_asset_references VALUES (TG_TABLE_NAME, resource_key, selected::uuid);
                END IF;
            END LOOP;
            RETURN NEW;
        END $$;
    """)
    for table, columns in (
        ("agents", "icon, prompt_chips"),
        ("tools", "configuration"),
        ("knowledge_bases", "config"),
        ("artifacts", "icon"),
        ("mention_types", "icon"),
        ("mcp_servers", "icon"),
        ("agent_definition_versions", "document"),
        ("tool_definition_versions", "document"),
        ("conversation_parts", "display_metadata"),
    ):
        op.execute(f"""
            CREATE TRIGGER {table}_icon_asset_references
            AFTER INSERT OR DELETE OR UPDATE OF {columns} ON {table}
            FOR EACH ROW EXECUTE FUNCTION sync_icon_asset_references()
        """)


def downgrade() -> None:
    # Reject downgrade while uploads exist; silently dropping assets would break persisted selections.
    connection = op.get_bind()
    if connection.execute(sa.text("SELECT EXISTS(SELECT 1 FROM icon_assets)")).scalar():
        raise RuntimeError("Remove tenant icon assignments and uploads before downgrading.")
    for table in (
        "agents",
        "tools",
        "knowledge_bases",
        "artifacts",
        "mention_types",
        "mcp_servers",
        "agent_definition_versions",
        "tool_definition_versions",
        "conversation_parts",
    ):
        op.execute(f"DROP TRIGGER {table}_icon_asset_references ON {table}")
    op.execute("DROP FUNCTION sync_icon_asset_references()")
    op.drop_table("icon_asset_references")
    op.drop_table("icon_assets")
