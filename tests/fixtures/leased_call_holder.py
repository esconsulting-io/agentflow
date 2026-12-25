"""Hold one leased background registration until this process is killed.

Usage: python -m tests.fixtures.leased_call_holder <call_id> <tenant> <user_id> <lease_seconds>
"""

import asyncio
import sys

from agentflow_core import cancellation
from agentflow_core.context.call_registration import register_call


async def _hold(call_id: str, tenant: str, user_id: str) -> None:
    token = await register_call(call_id, tenant=tenant, user_id=user_id, require_distributed=True)
    if token.is_set():
        raise SystemExit("registration failed closed")
    print("registered", flush=True)
    await asyncio.Event().wait()


if __name__ == "__main__":
    call_id, tenant, user_id, lease_seconds = sys.argv[1:5]
    # A short lease keeps the kill-to-expiry window test-sized; renewal keeps its production ratio.
    cancellation._DISTRIBUTED_ACTIVE_LEASE_SECONDS = int(lease_seconds)
    cancellation._DISTRIBUTED_ACTIVE_RENEW_SECONDS = max(1, int(lease_seconds) // 3)
    asyncio.run(_hold(call_id, tenant, user_id))
