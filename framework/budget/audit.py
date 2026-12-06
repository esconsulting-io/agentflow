"""Transaction-bound evidence for immediate administrative budget changes.

This is not spend evidence or a second policy store. The caller writes the
authoritative definition and its audit row in the same tenant transaction.
"""

from __future__ import annotations

from datetime import datetime
import json
from typing import Any
import uuid

import sqlalchemy as sa


async def audit_budget_change(
    session: Any,
    *,
    resource_type: str,
    resource_id: str,
    actor_id: str,
    old_value: dict[str, Any] | None,
    new_value: dict[str, Any] | None,
    request_id: str | None = None,
    reason: str = "Administrative budget update",
) -> datetime:
    from framework.database.connection import (  # noqa: PLC0415  # LAYER-1: cycle via framework.database.connection
        get_current_tenant,
    )

    tenant_name = get_current_tenant()
    if tenant_name is None:
        raise ValueError("Budget changes require an explicit tenant context")
    return await record_budget_change_in_session(
        session,
        tenant_name=tenant_name,
        resource_type=resource_type,
        resource_id=resource_id,
        actor_id=actor_id,
        request_id=request_id if request_id is not None else str(uuid.uuid4()),
        reason=reason,
        old_value=old_value,
        new_value=new_value,
    )


async def record_budget_change_in_session(
    session: Any,
    *,
    tenant_name: str,
    resource_type: str,
    resource_id: str,
    actor_id: str,
    request_id: str,
    reason: str,
    old_value: dict[str, Any] | None,
    new_value: dict[str, Any] | None,
) -> datetime:
    """Record one committed change, effective immediately for new attempts only.

    No commit or independent session occurs here. Database time is authoritative;
    callers cannot backdate changes. Historical attempt snapshots are never read
    or rewritten. JSON null represents an absent override, not an empty policy.
    """
    for name, value, limit in (
        ("tenant_name", tenant_name, 255),
        ("resource_type", resource_type, 128),
        ("resource_id", resource_id, 1024),
        ("actor_id", actor_id, 512),
        ("request_id", request_id, 128),
        ("reason", reason, 1000),
    ):
        if not isinstance(value, str) or not value or value != value.strip() or len(value) > limit:
            raise ValueError(f"{name} must be canonical non-empty text of at most {limit} characters")
    for value in (old_value, new_value):
        if value is not None and not isinstance(value, dict):
            raise ValueError("Budget audit values must be objects or null")
    return await session.scalar(
        sa.text(
            """
            INSERT INTO budget_change_audit
                (tenant_name, resource_type, resource_id, actor_id, request_id, reason, old_value, new_value)
            VALUES (:tenant_name, :resource_type, :resource_id, :actor_id, :request_id, :reason,
                    CAST(:old_value AS jsonb), CAST(:new_value AS jsonb))
            RETURNING effective_from
            """
        ),
        {
            "tenant_name": tenant_name,
            "resource_type": resource_type,
            "resource_id": resource_id,
            "actor_id": actor_id,
            "request_id": request_id,
            "reason": reason,
            "old_value": json.dumps(old_value, allow_nan=False),
            "new_value": json.dumps(new_value, allow_nan=False),
        },
    )
