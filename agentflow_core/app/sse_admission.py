"""HTTP admission for SSE streams: the 503 a client gets when streaming capacity is full.

``framework.streaming.capacity`` decides whether a slot is free and stays transport-neutral (ERR-3); this module turns a
refusal into the HTTP response.
"""

from __future__ import annotations

from agentflow_core.app.api_errors import ApiError
from agentflow_core.error_codes import ErrorCode
from agentflow_core.streaming import capacity
from agentflow_core.streaming.capacity import SseSlotLease


async def acquire_sse_slot_or_503(
    *,
    tenant_id: str | None,
    user_id: str | None,
) -> SseSlotLease:
    lease = await capacity.try_acquire_sse_slot(tenant_id=tenant_id, user_id=user_id)
    if lease is None:
        raise ApiError(
            503, ErrorCode.STREAM_CAPACITY_EXHAUSTED, "Server at streaming capacity", headers={"Retry-After": "1"}
        )
    return lease
