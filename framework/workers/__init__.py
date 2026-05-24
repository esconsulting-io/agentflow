"""
Worker infrastructure for AgentFlow.

This module provides base classes and utilities for background workers

Workers read the TENANT environment variable and acquire sessions via
``framework.database.connection.get_async_session()`` so they share the
tenant pgbouncer pool with request handlers.

Usage:
    # In your worker script:
    from framework.database.connection import get_async_session, tenant_context
    from framework.workers import TenantWorker

    class MyWorker(TenantWorker):
        async def run(self):
            async with tenant_context(self.tenant), get_async_session() as session:
                # Do work scoped to tenant...
                pass

    if __name__ == "__main__":
        import asyncio
        worker = MyWorker()
        asyncio.run(worker.start())
"""

from framework.workers.base import TenantWorker, get_tenant_from_env
from framework.workers.batch_worker import BatchJobWorker
from framework.workers.scheduled_wake_worker import ScheduledWakeWorker

__all__ = [
    "TenantWorker",
    "get_tenant_from_env",
    "BatchJobWorker",
    "ScheduledWakeWorker",
]
