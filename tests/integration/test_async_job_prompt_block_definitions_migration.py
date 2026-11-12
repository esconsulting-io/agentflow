"""Migration 0338 rewrites stored sub-agent job contexts to prompt-block definitions the runtime can parse."""

from __future__ import annotations

import json
import os
from typing import Any
from uuid import uuid4

from alembic import command
from alembic.config import Config
import pytest
import sqlalchemy as sa

from framework.database.base import PromptBlockDefinition
from framework.execution.runtime_context import RuntimeContext
from tests.fixtures.session_database import record_provisioned_database

pytestmark = [pytest.mark.integration, pytest.mark.database]

_BEFORE = "0337_archive_python_function_code_tools"
_REVISION = "0338_async_job_prompt_block_definitions"

_DEFINITION = {
    "name": "child_role",
    "description": "Child role",
    "message": "system",
    "type": "static",
    "mode": "cached",
    "scope": "conversation",
    "tags": [],
    "order": 20,
    "ttl": None,
    "agents": [],
    "owner_agent_id": None,
    "owner_scope": None,
    "body": "Tenant child role.",
    "available": True,
    "revision": 3,
}
_DYNAMIC_DEFINITION = {**_DEFINITION, "name": "crm_context", "type": "dynamic", "body": None, "order": None}
# A row as the previous build serialized it: persisted identity and timestamps, plus the ``content`` copy.
_EARLIER_ROW = {
    **_DEFINITION,
    "id": "pb-1",
    "created_by": "user-1",
    "created_at": "2026-11-01T12:00:00",
    "updated_at": "2026-11-02T12:00:00",
    "content": "Tenant child role.",
}
_EARLIER_DYNAMIC_ROW = {
    **_DYNAMIC_DEFINITION,
    "id": "pb-2",
    "created_by": None,
    "created_at": "2026-11-01T12:00:00",
    "updated_at": "2026-11-01T12:00:00",
}


def _job_metadata(request_context: dict[str, Any]) -> dict[str, Any]:
    return {
        "operation": "sub_agent_async",
        "config": {"tool_name": "ChildAgent", "request_context": request_context},
        "tenant_id": "tenant-a",
        "idempotency_key": None,
    }


def _metadata(connection: sa.Connection, job_id: str) -> dict[str, Any]:
    return connection.execute(sa.text("SELECT metadata FROM batch_jobs WHERE id = :id"), {"id": job_id}).scalar_one()


def test_upgrade_rewrites_queued_and_finished_job_contexts() -> None:
    admin_url = sa.make_url(os.environ["DATABASE_URL"]).set(drivername="postgresql+psycopg")
    name = f"async_job_prompt_definitions_{uuid4().hex}"
    admin = sa.create_engine(admin_url, isolation_level="AUTOCOMMIT")
    engine = sa.create_engine(admin_url.set(database=name))
    config = Config("alembic.ini")
    config.attributes["database_url"] = admin_url.set(database=name).render_as_string(hide_password=False)
    jobs = {
        "queued-earlier": (
            "queued",
            {
                "db_prompt_block_rows": [_EARLIER_ROW, _EARLIER_DYNAMIC_ROW],
                "prompt_block_overrides": {"child_role": {**_EARLIER_ROW, "previous": {"body": "Old role."}}},
            },
        ),
        "completed-earlier": ("completed", {"db_prompt_block_rows": [_EARLIER_ROW]}),
        "current": ("queued", {"db_prompt_block_rows": [_DEFINITION], "prompt_block_overrides": {}}),
        "without-prompt-blocks": ("completed", {"user_timezone": "UTC"}),
    }
    try:
        with admin.connect() as connection:
            connection.exec_driver_sql(f'CREATE DATABASE "{name}"')
        record_provisioned_database(name)
        command.upgrade(config, _BEFORE)
        with engine.begin() as connection:
            for job_id, (status, request_context) in jobs.items():
                connection.execute(
                    sa.text(
                        "INSERT INTO batch_jobs (id, status, metadata) VALUES (:id, :status, CAST(:metadata AS jsonb))"
                    ),
                    {"id": job_id, "status": status, "metadata": json.dumps(_job_metadata(request_context))},
                )

        command.upgrade(config, _REVISION)
        with engine.connect() as connection:
            queued = _metadata(connection, "queued-earlier")["config"]["request_context"]
            assert queued == {
                "db_prompt_block_rows": [_DEFINITION, _DYNAMIC_DEFINITION],
                "prompt_block_overrides": {"child_role": _DEFINITION},
            }
            context = RuntimeContext.from_payload(queued)
            assert context.db_prompt_block_rows == [
                PromptBlockDefinition(**_DEFINITION),
                PromptBlockDefinition(**_DYNAMIC_DEFINITION),
            ]
            assert context.prompt_block_overrides == {"child_role": PromptBlockDefinition(**_DEFINITION)}
            assert _metadata(connection, "completed-earlier")["config"]["request_context"] == {
                "db_prompt_block_rows": [_DEFINITION]
            }
            for job_id in ("current", "without-prompt-blocks"):
                assert _metadata(connection, job_id) == _job_metadata(jobs[job_id][1])
    finally:
        engine.dispose()
        with admin.connect() as connection:
            connection.exec_driver_sql(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        admin.dispose()
