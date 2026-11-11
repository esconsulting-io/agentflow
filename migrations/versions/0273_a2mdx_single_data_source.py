"""Move inline A2MDX data into example_data without changing effective values.

Drain old application writers before upgrading: they can still persist @data.
The old renderer used a shallow merge with example_data taking precedence.
Both saved renderers and authoring drafts must preserve that exact merge.

Revision ID: 0273_a2mdx_single_data_source
Revises: 0272_budget_warning_deliveries
"""

from __future__ import annotations

import json
import re

from alembic import op
import sqlalchemy as sa

revision = "0273_a2mdx_single_data_source"
down_revision = "0272_budget_warning_deliveries"
branch_labels = None
depends_on = None
backward_compatible = False

# Frozen pre-cutover directive grammar; migrations must not import runtime parsers.
_DIRECTIVE_RE = re.compile(r"^@([A-Za-z][A-Za-z0-9_-]*)([^\n]*)$", re.MULTILINE)


def migrate_definition(source: str, example_data: dict) -> tuple[str, dict] | None:
    directives = list(_DIRECTIVE_RE.finditer(source))
    if not any(match.group(1) == "data" for match in directives):
        return None
    if [match.group(1) for match in directives] != ["surface", "data", "root"]:
        raise ValueError("Stored A2MDX directives must be @surface, @data, then @root")
    data, root = directives[1:]
    inline_data = json.loads(source[data.end() : root.start()])
    if not isinstance(inline_data, dict) or not isinstance(example_data, dict):
        raise ValueError("Stored A2MDX inline data and example_data must be JSON objects")
    # Old @root arguments were ignored; the new grammar has no arguments.
    rewritten = source[: data.start()] + "@root" + source[root.end() :]
    return rewritten, {**inline_data, **example_data}


def upgrade() -> None:
    bind = op.get_bind()
    bind.execute(sa.text("LOCK TABLE artifacts, artifact_instances IN SHARE ROW EXCLUSIVE MODE"))
    catalog_rows = bind.execute(
        sa.text("SELECT id, name, mdx_source, example_data, body FROM artifacts WHERE mdx_source LIKE '%@data%'")
    )
    for row in catalog_rows:
        migrated = migrate_definition(row.mdx_source, row.example_data)
        if migrated is None:
            continue
        source, data = migrated
        # Historical runtime content previously inherited inline defaults too.
        # Existing instance values win, just as they did in the old renderer.
        bind.execute(
            sa.text(
                "UPDATE artifact_instances SET content = CAST(:data AS jsonb) || content WHERE artifact_type = :name"
            ),
            {"data": json.dumps(data, allow_nan=False), "name": row.name},
        )
        body = row.body
        if data != row.example_data:
            # Keep the persisted runtime teaching contract aligned with its new required keys.
            prefix = "value types as this example:\n\n```json\n"
            old_example = prefix + json.dumps(row.example_data, indent=2, ensure_ascii=False) + "\n```"
            new_example = prefix + json.dumps(data, indent=2, ensure_ascii=False) + "\n```"
            if body.count(old_example) != 1:
                raise ValueError(f"Artifact {row.id} has no unique generated example in its teaching prompt")
            body = body.replace(old_example, new_example, 1)
        bind.execute(
            sa.text(
                "UPDATE artifacts SET mdx_source = :source, example_data = CAST(:data AS jsonb), body = :body "
                "WHERE id = :id"
            ),
            {"source": source, "data": json.dumps(data, allow_nan=False), "body": body, "id": row.id},
        )

    draft_rows = bind.execute(
        sa.text(
            """
            SELECT id, content->'mdx'->>'source' AS source, content->'example_data' AS example_data
            FROM artifact_instances
            WHERE artifact_type = 'draft_artifact_renderer'
              AND content->'mdx'->>'source' LIKE '%@data%'
            """
        )
    )
    for row in draft_rows:
        migrated = migrate_definition(row.source, row.example_data)
        if migrated is None:
            continue
        source, data = migrated
        bind.execute(
            sa.text(
                """
                UPDATE artifact_instances
                SET content = jsonb_set(
                    jsonb_set(content, '{mdx,source}', to_jsonb(CAST(:source AS text))),
                    '{example_data}', CAST(:data AS jsonb)
                )
                WHERE id = :id
                """
            ),
            {"source": source, "data": json.dumps(data, allow_nan=False), "id": row.id},
        )


def downgrade() -> None:
    # The old parser accepts documents without @data. Keep the lossless merged values.
    pass
