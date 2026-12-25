"""Job headers shared by the batch queue and transactional maintenance writers."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql.asyncpg import dialect as asyncpg_dialect

from agentflow_core.execution.model_policy_snapshot import RuntimeModelPolicyOverlay
from agentflow_core.execution.runtime_scope_snapshot import RuntimeScopeSnapshot


class _UnsetModelPolicyOverlay:
    __slots__ = ()


_UNSET_MODEL_POLICY_OVERLAY = _UnsetModelPolicyOverlay()


class _UnsetRuntimeScopeSnapshot:
    __slots__ = ()


_UNSET_RUNTIME_SCOPE_SNAPSHOT = _UnsetRuntimeScopeSnapshot()


@dataclass(frozen=True)
class JobMetadata:
    """Lightweight wrapper for metadata stored with each job."""

    operation: str | None = None
    config: dict[str, Any] | None = None
    idempotency_key: str | None = None
    retry_of_job_id: str | None = None
    retry_item_indexes: list[int] | None = None
    budget_context: dict[str, Any] | None = None
    model_policy_overlay: RuntimeModelPolicyOverlay | None | _UnsetModelPolicyOverlay = field(
        default=_UNSET_MODEL_POLICY_OVERLAY,
        repr=False,
    )
    runtime_scope_snapshot: RuntimeScopeSnapshot | None | _UnsetRuntimeScopeSnapshot = field(
        default=_UNSET_RUNTIME_SCOPE_SNAPSHOT,
        repr=False,
    )

    def to_json(self) -> str:
        payload = {
            "operation": self.operation,
            "config": self.config or {},
            "idempotency_key": self.idempotency_key,
        }
        if not isinstance(self.model_policy_overlay, _UnsetModelPolicyOverlay):
            if self.model_policy_overlay is not None and not isinstance(
                self.model_policy_overlay, RuntimeModelPolicyOverlay
            ):
                raise TypeError("model_policy_overlay must be RuntimeModelPolicyOverlay or None")
            payload["model_policy_overlay"] = (
                self.model_policy_overlay.to_payload() if self.model_policy_overlay is not None else None
            )
        if not isinstance(self.runtime_scope_snapshot, _UnsetRuntimeScopeSnapshot):
            if self.runtime_scope_snapshot is not None and not isinstance(
                self.runtime_scope_snapshot, RuntimeScopeSnapshot
            ):
                raise TypeError("runtime_scope_snapshot must be RuntimeScopeSnapshot or None")
            payload["runtime_scope_snapshot"] = (
                self.runtime_scope_snapshot.to_payload() if self.runtime_scope_snapshot is not None else None
            )
        if self.retry_of_job_id is not None:
            payload["retry_of_job_id"] = self.retry_of_job_id
        if self.retry_item_indexes is not None:
            payload["retry_item_indexes"] = self.retry_item_indexes
        if self.budget_context is not None:
            payload["budget_context"] = self.budget_context
        return json.dumps(payload)


_INSERT_JOB_HEADER = sa.text("""
    INSERT INTO batch_jobs (
        id, created_by_user_id, status, total_items, processed_items, metadata, created_at, run_after, started_at
    ) VALUES (
        :job_id, :user_id, :status, :total, 0, :metadata, statement_timestamp(), :run_after, NULL
    )
    ON CONFLICT (id) DO NOTHING
    RETURNING id
""")


async def create_maintenance_job_on_connection(connection: Any, *, job_id: str, metadata: JobMetadata) -> None:
    """Create a fresh empty cleanup job inside an owned asyncpg mutation transaction."""
    if metadata.operation != "kb_object_purge":
        raise ValueError("This transaction seam only supports code-owned KB object cleanup")
    values = {
        "job_id": job_id,
        "user_id": None,
        "status": "queued",
        "total": 0,
        "metadata": metadata.to_json(),
        "run_after": None,
    }
    compiled = _INSERT_JOB_HEADER.compile(dialect=asyncpg_dialect())
    assert compiled.positiontup is not None
    inserted = await connection.fetchval(str(compiled), *(values[name] for name in compiled.positiontup))
    if inserted is None:
        raise ValueError("Maintenance job identity is already in use")


def background_display_config(display_metadata: dict[str, Any] | None) -> dict[str, str]:
    if not display_metadata:
        return {}

    display_config: dict[str, str] = {}
    fields = (
        ("display_name", "display_name"),
        ("icon", "display_icon"),
        ("icon_color", "display_icon_color"),
    )
    for source_key, output_key in fields:
        value = display_metadata.get(source_key)
        if isinstance(value, str) and value:
            display_config[output_key] = value
    return display_config
