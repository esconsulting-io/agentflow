"""Stored tool credential keys are stripped from tool configurations and job payloads; other values stay."""

from __future__ import annotations

import importlib
import json
import os

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from agentflow_core.database.connection import parse_database_url
from agentflow_core.scripts.count_dead_tool_credential_keys import COUNT_JOB_KEYS_SQL, COUNT_TOOL_KEYS_SQL

pytestmark = [pytest.mark.integration, pytest.mark.database]

_ENCRYPTED = {"__type": "agentflow.encrypted_tool_credentials.v1", "ciphertext": "stored-ciphertext"}


def test_upgrade_strips_dead_credential_keys_keeps_other_values_and_reruns_safely(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    migration = importlib.import_module("agentflow_core.migrations.versions.0353_strip_dead_tool_credential_keys")
    url = parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")
    engine = sa.create_engine(url)
    tool_configurations = {
        "encrypted": {"sandbox_mode": "sugarbun", "credentials": _ENCRYPTED, "tags": ["crm"]},
        "plaintext_null": {"credentials": None, "export_name": "lookup"},
        "requirements": {"credential_requirements": [], "toolkit": {"id": "kit"}},
        "both": {"credentials": _ENCRYPTED, "credential_requirements": [], "icon": "bolt"},
        "clean": {"icon": "bolt", "client_dependencies": ["example_crm"]},
        "array": ["credentials"],
        "empty": None,
    }
    runtime = {"skills": ["skill_1"], "user_timezone": "America/New_York"}
    job_metadata = {
        "tool_job": {
            "operation": "tool_async",
            "config": {"tool_runtime": {**runtime, "mcp_use_user_credential": True}},
        },
        "sub_agent_job": {
            "operation": "sub_agent_async",
            "config": {"mcp_use_user_credential": True, "request_context": {"skills": ["skill_1"]}},
        },
        "clean_job": {"operation": "tool_async", "config": {"tool_runtime": runtime}},
        "no_config": {"operation": "kb_index"},
        "null_metadata": None,
    }

    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text("CREATE TEMP TABLE tools (name text PRIMARY KEY, configuration jsonb) ON COMMIT DROP")
            )
            connection.execute(
                sa.text("CREATE TEMP TABLE batch_jobs (id text PRIMARY KEY, metadata jsonb) ON COMMIT DROP")
            )
            connection.execute(
                sa.text("INSERT INTO tools VALUES (:name, CAST(:config AS jsonb))"),
                [
                    {"name": name, "config": None if config is None else json.dumps(config)}
                    for name, config in tool_configurations.items()
                ],
            )
            connection.execute(
                sa.text("INSERT INTO batch_jobs VALUES (:id, CAST(:metadata AS jsonb))"),
                [
                    {"id": job_id, "metadata": None if metadata is None else json.dumps(metadata)}
                    for job_id, metadata in job_metadata.items()
                ],
            )
            counts_before = {
                **connection.execute(sa.text(COUNT_TOOL_KEYS_SQL)).mappings().one(),
                **connection.execute(sa.text(COUNT_JOB_KEYS_SQL)).mappings().one(),
            }
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

            migration.upgrade()
            tools_once = dict(connection.execute(sa.text("SELECT name, configuration FROM tools")).all())
            jobs_once = dict(connection.execute(sa.text("SELECT id, metadata FROM batch_jobs")).all())
            migration.upgrade()

            tools = dict(connection.execute(sa.text("SELECT name, configuration FROM tools")).all())
            jobs = dict(connection.execute(sa.text("SELECT id, metadata FROM batch_jobs")).all())
            counts_after = {
                **connection.execute(sa.text(COUNT_TOOL_KEYS_SQL)).mappings().one(),
                **connection.execute(sa.text(COUNT_JOB_KEYS_SQL)).mappings().one(),
            }
    finally:
        engine.dispose()

    assert counts_before == {
        "tools_with_credentials": 3,
        "tools_with_credentials_object": 2,
        "tools_with_credential_requirements": 2,
        "jobs_with_config_mcp_use_user_credential": 1,
        "jobs_with_tool_runtime_mcp_use_user_credential": 1,
    }
    assert counts_after == dict.fromkeys(counts_before, 0)
    assert (
        tools
        == tools_once
        == {
            "encrypted": {"sandbox_mode": "sugarbun", "tags": ["crm"]},
            "plaintext_null": {"export_name": "lookup"},
            "requirements": {"toolkit": {"id": "kit"}},
            "both": {"icon": "bolt"},
            "clean": {"icon": "bolt", "client_dependencies": ["example_crm"]},
            "array": ["credentials"],
            "empty": None,
        }
    )
    assert (
        jobs
        == jobs_once
        == {
            "tool_job": {"operation": "tool_async", "config": {"tool_runtime": runtime}},
            "sub_agent_job": {"operation": "sub_agent_async", "config": {"request_context": {"skills": ["skill_1"]}}},
            "clean_job": {"operation": "tool_async", "config": {"tool_runtime": runtime}},
            "no_config": {"operation": "kb_index"},
            "null_metadata": None,
        }
    )
