"""HTTP admission for SSE streams: the 503 a client gets when streaming capacity is full.

``framework.streaming.capacity`` decides whether a slot is free and stays transport-neutral (ERR-3); this module turns a
refusal into the HTTP response.
"""

from __future__ import annotations

from fastapi import HTTPException

from framework.streaming import capacity
from framework.streaming.capacity import SseSlotLease


async def acquire_sse_slot_or_503(
    *,
    tenant_id: str | None,
    user_id: str | None,
) -> SseSlotLease:
    lease = await capacity.try_acquire_sse_slot(tenant_id=tenant_id, user_id=user_id)
    if lease is None:
        raise HTTPException(status_code=503, detail="Server at streaming capacity", headers={"Retry-After": "1"})
    return lease
