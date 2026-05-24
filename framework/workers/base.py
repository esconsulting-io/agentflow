"""
Base worker class for AgentFlow.

Provides the foundation for tenant-scoped background workers,
where TENANT is passed via environment variable.
"""

from abc import ABC, abstractmethod
import asyncio
import os

from framework.agents.agent_factory import AgentFactory
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


def get_tenant_from_env() -> str:
    """
    Get tenant name from TENANT environment variable.

    Raises:
        ValueError: If TENANT is not set

    Returns:
        The tenant name
    """
    tenant = os.environ.get("TENANT")
    if not tenant:
        raise ValueError(
            "No tenant provided. Set TENANT environment variable. "
            "This is required for database-per-tenant architecture."
        )
    return tenant.strip()


class TenantWorker(ABC):
    """
    Base class for tenant-scoped background workers.

    Reads TENANT from environment variable and shares the tenant database
    pool with request handlers via ``framework.database.connection``.

    Subclasses must implement the `run()` method with their
    specific worker logic. To acquire a session, use
    ``framework.database.connection.get_async_session()`` inside
    ``tenant_context(self.tenant)`` (the lifespan-managed workers
    already wrap each poll in ``tenant_context``).

    Usage:
        from framework.database.connection import get_async_session, tenant_context

        class MyWorker(TenantWorker):
            async def run(self):
                async with tenant_context(self.tenant), get_async_session() as session:
                    # Do work...
                    pass

        if __name__ == "__main__":
            worker = MyWorker()
            asyncio.run(worker.start())

    Or with manual tenant specification (for testing):
        worker = MyWorker(tenant="test-tenant")
        asyncio.run(worker.start())
    """

    def __init__(self, tenant: str | None = None):
        """
        Initialize the worker.

        Args:
            tenant: Optional tenant name. If not provided, reads from TENANT environment variable.
        """
        self.tenant = tenant or get_tenant_from_env()

        logger.info(f"Initializing {self.__class__.__name__} for tenant '{self.tenant}'")

    @abstractmethod
    async def run(self) -> None:
        """
        Execute the worker's main logic.

        Subclasses must implement this method.
        """
        pass

    async def setup(self) -> None:  # noqa: B027
        """
        Optional setup hook called before run().

        Override this to perform any initialization needed
        before the main work begins.
        """
        pass

    async def teardown(self) -> None:  # noqa: B027
        """
        Optional teardown hook called after run() completes.

        Override this to perform cleanup after the main work.
        """
        pass

    async def start(self) -> None:
        """
        Start the worker.

        Calls setup(), run(), and teardown() in sequence.
        Handles errors and ensures teardown is always called.
        """
        logger.info(f"Starting {self.__class__.__name__} for tenant '{self.tenant}'")

        try:
            AgentFactory.ensure_implementations_registered()
            await self.setup()
            await self.run()
            logger.info(f"{self.__class__.__name__} completed successfully for tenant '{self.tenant}'")
        except Exception as e:
            logger.error(f"{self.__class__.__name__} failed for tenant '{self.tenant}': {e}", exc_info=True)
            raise
        finally:
            await self.teardown()

    def run_sync(self) -> None:
        """
        Synchronous entry point for running the worker.

        Useful for CLI scripts:
            if __name__ == "__main__":
                worker = MyWorker()
                worker.run_sync()
        """
        asyncio.run(self.start())


class PollingWorker(TenantWorker):
    """
    Base class for workers that poll for work at regular intervals.

    Useful for workers that need to continuously check for new work,
    like email polling or queue processing.

    Usage:
        class EmailPollingWorker(PollingWorker):
            poll_interval = 60  # Check every 60 seconds

            async def poll(self):
                # Check for new emails, process them
                pass
    """

    poll_interval: int = 30  # Default 30 seconds between polls
    max_iterations: int | None = None  # None = run forever

    @abstractmethod
    async def poll(self) -> None:
        """
        Execute one polling iteration.

        Subclasses must implement this method.
        """
        pass

    async def run(self) -> None:
        """Execute the polling loop."""
        iteration = 0

        while True:
            iteration += 1
            logger.debug(f"Poll iteration {iteration} for tenant '{self.tenant}'")

            try:
                await self.poll()
            except Exception as e:
                logger.error(f"Poll iteration {iteration} failed for tenant '{self.tenant}': {e}", exc_info=True)
                # Continue polling despite errors

            # Check if we've reached max iterations
            if self.max_iterations is not None and iteration >= self.max_iterations:
                logger.info(f"Reached max iterations ({self.max_iterations}), stopping")
                break

            # Wait before next poll
            await asyncio.sleep(self.poll_interval)
