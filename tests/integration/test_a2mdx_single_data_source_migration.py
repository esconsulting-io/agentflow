"""The A2MDX upgrade preserves effective data and accepts the old directive grammar."""

from __future__ import annotations

import importlib
import json
import os

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from agentflow_core.artifacts.custom_renderer import CustomArtifactDefinition
from agentflow_core.database.connection import parse_database_url

pytestmark = [pytest.mark.integration, pytest.mark.database]


def test_upgrade_preserves_catalog_and_draft_data(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = importlib.import_module("agentflow_core.migrations.versions.0273_a2mdx_single_data_source")
    url = parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")
    engine = sa.create_engine(url)
    root = '<Text id="health">{{/health}} {{/priority}}</Text>'
    examples = [
        ("@data", "@root", "\n", {"priority": "high"}),
        ("@data  ", "@root\t", "\n", {"health": "overridden", "priority": "high"}),
        ("@data", "@root", "\r\n", {"priority": "high"}),
    ]
    cases = []
    for data_line, root_line, newline, example in examples:
        source = newline.join(["@surface health catalog=basic", data_line, '{"health":"healthy"}', root_line, root])
        cases.append((source, example, {"health": "healthy", **example}))
    literal = '@surface literal catalog=basic\n@root\n<Text id="text">Use @data as text</Text>'
    cases.append((literal, {}, {}))
    cases.append(('@surface static catalog=basic\n@root\n<Text id="text">Static</Text>', {}, {}))
    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "CREATE TEMP TABLE artifacts "
                    "(id text PRIMARY KEY, name text, mdx_source text, example_data jsonb, body text)"
                )
            )
            connection.execute(
                sa.text("CREATE TEMP TABLE artifact_instances (id text PRIMARY KEY, artifact_type text, content jsonb)")
            )
            for index, (source, example, _) in enumerate(cases):
                connection.execute(
                    sa.text("INSERT INTO artifacts VALUES (:id, :id, :source, CAST(:data AS jsonb), :body)"),
                    {
                        "id": str(index),
                        "source": source,
                        "data": json.dumps(example),
                        "body": "Instructions.\nvalue types as this example:\n\n```json\n"
                        + json.dumps(example, indent=2, ensure_ascii=False)
                        + "\n```\nKeep this instruction.",
                    },
                )
                content = {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": example}
                connection.execute(
                    sa.text(
                        "INSERT INTO artifact_instances VALUES "
                        "(:id, 'draft_artifact_renderer', CAST(:content AS jsonb))"
                    ),
                    {"id": str(index), "content": json.dumps(content)},
                )
                connection.execute(
                    sa.text("INSERT INTO artifact_instances VALUES (:runtime_id, :type, CAST(:data AS jsonb))"),
                    {
                        "runtime_id": f"runtime-{index}",
                        "type": str(index),
                        "data": json.dumps({**example, "priority": "runtime"} if index < 3 else example),
                    },
                )
            untouched = {
                "mdx": {"source": cases[0][0], "body": "value types as this example:\n\n```json\n{}\n```"},
                "example_data": {},
                "other": "keep",
            }
            connection.execute(
                sa.text("INSERT INTO artifact_instances VALUES ('other', 'other_type', CAST(:content AS jsonb))"),
                {"content": json.dumps(untouched)},
            )
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
            migration.upgrade()
            # Re-running must neither lose data nor interpret literal @data as a directive.
            migration.upgrade()
            assert (
                connection.execute(sa.text("SELECT content FROM artifact_instances WHERE id = 'other'")).scalar_one()
                == untouched
            )
            for index, (source, _, expected) in enumerate(cases):
                row = connection.execute(
                    sa.text("SELECT mdx_source, example_data, body FROM artifacts WHERE id = :id"), {"id": str(index)}
                ).one()
                content = connection.execute(
                    sa.text("SELECT content FROM artifact_instances WHERE id = :id"), {"id": str(index)}
                ).scalar_one()
                assert row.example_data == expected
                runtime = connection.execute(
                    sa.text("SELECT content FROM artifact_instances WHERE id = :id"),
                    {"id": f"runtime-{index}"},
                ).scalar_one()
                assert runtime == ({**expected, "priority": "runtime"} if index < 3 else expected)
                assert row.body == (
                    "Instructions.\nvalue types as this example:\n\n```json\n"
                    + json.dumps(expected, indent=2, ensure_ascii=False)
                    + "\n```\nKeep this instruction."
                )
                assert content == {"mdx": {"source": row.mdx_source, "catalog_id": "basic"}, "example_data": expected}
                CustomArtifactDefinition.model_validate(content)
                if index >= len(examples):
                    assert row.mdx_source == source
                else:
                    assert row.mdx_source.endswith(root)
            # A bad draft must roll back catalog rewrites in the same migration transaction.
            connection.execute(
                sa.text(
                    "UPDATE artifacts SET mdx_source = :source, example_data = '{}'::jsonb, body = :body WHERE id = '0'"
                ),
                {"source": cases[0][0], "body": "value types as this example:\n\n```json\n{}\n```"},
            )
            malformed = {
                "mdx": {"source": '@surface broken\n@data\n[]\n@root\n<Text id="x">x</Text>'},
                "example_data": {},
            }
            connection.execute(
                sa.text(
                    "INSERT INTO artifact_instances VALUES ('bad', 'draft_artifact_renderer', CAST(:content AS jsonb))"
                ),
                {"content": json.dumps(malformed)},
            )
            with pytest.raises(ValueError, match="must be JSON objects"), connection.begin_nested():
                migration.upgrade()
            row = connection.execute(
                sa.text("SELECT mdx_source, example_data, body FROM artifacts WHERE id = '0'")
            ).one()
            assert row.mdx_source == cases[0][0]
            assert row.example_data == {}
    finally:
        engine.dispose()
