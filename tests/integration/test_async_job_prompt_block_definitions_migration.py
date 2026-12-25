"""Migration 0338 rewrites stored sub-agent job contexts to prompt-block definitions the runtime can parse."""

from __future__ import annotations

import json
from typing import Any

from alembic import command
import pytest
import sqlalchemy as sa

from agentflow_core.database.base import PromptBlockDefinition
from agentflow_core.execution.runtime_context import RuntimeContext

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


def test_upgrade_rewrites_queued_and_finished_job_contexts(database_at) -> None:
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
    with database_at(_BEFORE) as (config, engine):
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
