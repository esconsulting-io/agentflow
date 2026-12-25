"""The deploy audit must see durable work before its retry/run time, without replaying it."""

from datetime import UTC, datetime, timedelta
import json
from uuid import uuid4

import pytest
from sqlalchemy import event, text
from sqlalchemy.engine import Engine

from agentflow_core.database.connection import get_database
from agentflow_core.scripts import audit_workload_readiness as audit

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_readiness_inventories_legacy_and_future_scope_work_without_replay(processing_tenant):
    db = await get_database()
    prefix = f"readiness-{uuid4()}"
    future = datetime.now(UTC) + timedelta(days=30)
    valid = {"runtime_provider": None, "runtime_scope_path": [], "runtime_effective_config": {}, "runtime_context": {}}
    statements = []

    def query(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement)

    def observe_connection(connection):
        # Count every audit statement after the driver's one-time dialect setup.
        event.listen(connection, "before_cursor_execute", query)

    jobs = []
    for index, snapshot in enumerate(["missing", None, valid, {"runtime_provider": None}]):
        metadata = {
            "operation": "tool_async",
            "tenant_id": processing_tenant,
            "config": {"tool_runtime": {"secret": "must-not-be-reported"}},
        }
        if snapshot != "missing":
            metadata["runtime_scope_snapshot"] = snapshot
        jobs.append(
            {
                "id": f"{prefix}-{index}",
                "metadata": json.dumps(metadata),
                "status": "processing" if index == 3 else "queued",
                "run_after": future,
            }
        )
    # A terminal child can still own a future completion intent. Its missing scope is not safe to invent.
    jobs.append(
        {
            "id": f"{prefix}-terminal",
            "metadata": json.dumps({"operation": "sub_agent_async"}),
            "status": "completed",
            "run_after": future,
        }
    )
    # Dedicated service work and cancellation do not enter the strict queued-user restore.
    for operation in ("slack_turn", "system_kb_reindex", "subtree_cancellation", "slide_deck_prepare"):
        jobs.append(
            {
                "id": f"{prefix}-{operation}",
                "metadata": json.dumps({"operation": operation}),
                "status": "queued",
                "run_after": future,
            }
        )
    # Exceed one fetch buffer and the report's sample cap; each remains real durable work.
    for index in range(130):
        jobs.append(
            {
                "id": f"{prefix}-extra-{index}",
                "metadata": json.dumps({"operation": "sub_agent_async"}),
                "status": "queued",
                "run_after": future,
            }
        )
    claim_time = datetime.now(UTC) - timedelta(minutes=2)
    for job in jobs:
        processing = job["status"] == "processing"
        job.update(
            claim_token=str(uuid4()) if processing else None,
            claim_started_at=claim_time if processing else None,
            claim_owner_id=prefix if processing else None,
            lease_expires_at=claim_time + timedelta(seconds=60) if processing else None,
            heartbeat_at=claim_time if processing else None,
        )
    outbox = [
        {"handler": "question_answer_follow_up", "payload": {}},
        {"handler": "artifact_action_follow_up", "payload": {"runtime_scope_snapshot": None}},
        {"handler": "trigger_background_follow_up", "payload": {"job_id": f"{prefix}-terminal"}},
        {"handler": "record_text_segment", "payload": {"text": "not a scope-admitted operation"}},
    ]
    async with db.async_session_factory() as session:
        await session.execute(
            text(
                "INSERT INTO batch_jobs (id,status,metadata,run_after,claim_token,claim_started_at,"
                "claim_owner_id,lease_expires_at,heartbeat_at) "
                "VALUES (:id,:status,CAST(:metadata AS jsonb),:run_after,CAST(:claim_token AS uuid),"
                ":claim_started_at,:claim_owner_id,:lease_expires_at,:heartbeat_at)"
            ),
            jobs,
        )
        for entry in outbox:
            await session.execute(
                text(
                    "INSERT INTO persistence_outbox (handler,payload,next_retry_at) "
                    "VALUES (:handler,CAST(:payload AS jsonb),:future)"
                ),
                {"handler": entry["handler"], "payload": json.dumps(entry["payload"]), "future": future},
            )
        await session.execute(
            text(
                "INSERT INTO scheduled_jobs (job_type,schedule,next_run_at) "
                "VALUES ('wiki_page_version_reaper','0 0 * * *',:future) "
                "ON CONFLICT (job_type) DO UPDATE SET next_run_at = EXCLUDED.next_run_at"
            ),
            {"future": future},
        )
        await session.commit()
    event.listen(Engine, "engine_connect", observe_connection)
    try:
        backlog = await audit._read_backlog(processing_tenant)
    finally:
        event.remove(Engine, "engine_connect", observe_connection)
    inventory = backlog["scope_snapshot_inventory"]
    assert inventory.total == 137
    assert inventory.counts == {
        "batch_job": {"missing": 131, "valid_null": 1, "valid_object": 1, "invalid": 1},
        "outbox": {"missing": 1, "valid_null": 1},
        "background_completion_outbox": {"missing": 1},
    }
    assert len(inventory.incompatible_samples) == 10
    assert {sample["reason"] for sample in inventory.incompatible_samples} <= {"missing", "invalid"}
    assert "must-not-be-reported" not in json.dumps(audit.asdict(inventory))
    assert backlog["claimable_outbox_entries"] == 0
    assert backlog["future_scheduled_jobs"] == 1
    report = audit.TenantWorkloadReadiness(
        tenant=processing_tenant,
        openrouter_configured=True,
        native_integration_configured=False,
        native_integration_ok=None,
        native_integration_error=None,
        due_scheduled_jobs=0,
        oldest_scheduled_job_at=None,
        active_scheduled_executions=0,
        claimable_outbox_entries=0,
        oldest_outbox_entry_at=None,
        future_scheduled_jobs=1,
        scope_snapshot_inventory=inventory,
    )
    assert audit.audit_failures(
        [report], require_openrouter=False, native_integration_id=None, backlog_policy="require-empty"
    ) == [
        f"{processing_tenant}: 137 unsettled snapshot-admitted workload entries require review (including future work)"
    ]
    assert (
        audit.audit_failures(
            [report], require_openrouter=False, native_integration_id=None, backlog_policy="reviewed-existing"
        )
        == []
    )
    assert len(statements) == 4  # Two fixed transaction setup statements, then two inventory statements.
    assert statements[0] == "SET TRANSACTION READ ONLY"
    assert all(statement.lstrip().startswith("SELECT") for statement in statements[1:])
    async with db.async_session_factory() as session:
        rows = (
            (
                await session.execute(
                    text("SELECT id,status,metadata,run_after FROM batch_jobs WHERE id LIKE :prefix"),
                    {"prefix": prefix + "%"},
                )
            )
            .mappings()
            .all()
        )
        assert len(rows) == len(jobs)
        assert {row["id"]: row["status"] for row in rows} == {row["id"]: row["status"] for row in jobs}
        assert {row["id"]: row["metadata"] for row in rows} == {row["id"]: json.loads(row["metadata"]) for row in jobs}
        assert all(row["run_after"] == future for row in rows)
        assert (await session.execute(text("SELECT count(*) FROM persistence_outbox"))).scalar_one() == 4
