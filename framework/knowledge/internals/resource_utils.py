"""
Resource management utilities for proper cleanup and connection pooling.

This module provides async context managers and resource tracking to prevent
memory leaks and connection pool exhaustion in vector databases and other resources.
"""

import asyncio
import logging
import weakref
from collections import defaultdict
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, TypeVar

logger = logging.getLogger(__name__)

T = TypeVar("T")


@dataclass
class ResourceStats:
    """Statistics for resource usage tracking."""

    active_connections: int = 0
    total_created: int = 0
    total_destroyed: int = 0
    peak_connections: int = 0
    connection_errors: int = 0
    cleanup_errors: int = 0


class ResourceManager:
    """Central resource manager for tracking and cleanup."""

    def __init__(self):
        self._resources: dict[str, list[weakref.ReferenceType]] = defaultdict(list)
        self._stats: dict[str, ResourceStats] = defaultdict(ResourceStats)
        self._cleanup_tasks: list[asyncio.Task] = []
        self._shutdown_event = asyncio.Event()

    def register_resource(self, resource_type: str, resource: Any) -> None:
        """Register a resource for tracking."""
        self._resources[resource_type].append(
            weakref.ref(resource, self._cleanup_callback)
        )
        self._stats[resource_type].active_connections += 1
        self._stats[resource_type].total_created += 1
        self._stats[resource_type].peak_connections = max(
            self._stats[resource_type].peak_connections,
            self._stats[resource_type].active_connections,
        )

    def unregister_resource(self, resource_type: str, resource: Any) -> None:
        """Unregister a resource."""
        if resource_type in self._resources:
            # Remove the weak reference if it still exists
            self._resources[resource_type] = [
                ref
                for ref in self._resources[resource_type]
                if ref() is not None and ref() is not resource
            ]
            self._stats[resource_type].active_connections -= 1
            self._stats[resource_type].total_destroyed += 1

    def _cleanup_callback(self, weak_ref: weakref.ReferenceType) -> None:
        """Callback when a resource is garbage collected."""
        # Find which resource type this was and update stats
        for resource_type, refs in self._resources.items():
            if weak_ref in refs:
                self._stats[resource_type].active_connections -= 1
                self._stats[resource_type].total_destroyed += 1
                refs.remove(weak_ref)
                break

    async def get_stats(self, resource_type: str | None = None) -> dict[str, Any]:
        """Get resource usage statistics."""
        if resource_type:
            stats = self._stats.get(resource_type, ResourceStats())
            # Get detailed stats from active resources
            detailed_stats = {}
            async with self._lock:
                resources = list(self._resources.get(resource_type, {}).values())

            for resource in resources:
                try:
                    if hasattr(resource, "get_stats"):
                        resource_stats = await resource.get_stats()
                        detailed_stats[resource.__class__.__name__] = resource_stats
                except Exception as e:
                    logger.warning(f"Failed to get stats from {resource}: {e}")

            return {
                "resource_type": resource_type,
                "active_connections": stats.active_connections,
                "total_created": stats.total_created,
                "total_destroyed": stats.total_destroyed,
                "peak_connections": stats.peak_connections,
                "connection_errors": stats.connection_errors,
                "cleanup_errors": stats.cleanup_errors,
                "leak_count": stats.total_created - stats.total_destroyed,
                "detailed_stats": detailed_stats,
            }
        else:
            all_stats = {}
            for rt in self._stats.keys():
                all_stats[rt] = await self.get_stats(rt)
            return all_stats

    async def cleanup_stale_resources(self, resource_type: str | None = None) -> int:
        """Force cleanup of stale resources."""
        cleaned = 0
        resource_types = (
            [resource_type] if resource_type else list(self._resources.keys())
        )

        for rt in resource_types:
            # Clean up dead weak references
            self._resources[rt] = [
                ref for ref in self._resources[rt] if ref() is not None
            ]

            # Update stats
            actual_count = len(self._resources[rt])
            if actual_count != self._stats[rt].active_connections:
                logger.warning(
                    f"Resource count mismatch for {rt}: "
                    f"tracked={self._stats[rt].active_connections}, actual={actual_count}"
                )
                self._stats[rt].active_connections = actual_count
                cleaned += 1

        return cleaned

    async def shutdown(self) -> None:
        """Shutdown the resource manager and cleanup all resources."""
        logger.info("Shutting down resource manager")
        self._shutdown_event.set()

        # Cancel any pending cleanup tasks
        for task in self._cleanup_tasks:
            if not task.done():
                task.cancel()

        # Wait for tasks to complete
        if self._cleanup_tasks:
            await asyncio.gather(*self._cleanup_tasks, return_exceptions=True)

        # Final cleanup
        await self.cleanup_stale_resources()

        total_leaks = sum(
            stats.total_created - stats.total_destroyed
            for stats in self._stats.values()
        )
        if total_leaks > 0:
            logger.warning(
                f"Resource manager shutdown complete. Detected {total_leaks} potential resource leaks."
            )

    def schedule_cleanup(
        self, cleanup_func: Callable[[], Any], delay: float = 0
    ) -> None:
        """Schedule a cleanup task."""

        async def _run_cleanup():
            if delay > 0:
                await asyncio.sleep(delay)
            try:
                await cleanup_func()
            except Exception as e:
                logger.error(f"Error during scheduled cleanup: {e}")

        if not self._shutdown_event.is_set():
            task = asyncio.create_task(_run_cleanup())
            self._cleanup_tasks.append(task)


# Global resource manager instance
resource_manager = ResourceManager()


@asynccontextmanager
async def managed_connection(
    resource_type: str,
    connection_factory: Callable[..., Any],
    cleanup_func: Callable[[Any], Any] | None = None,
    **kwargs,
):
    """
    Async context manager for managed connections.

    Usage:
        async with managed_connection("chromadb", ChromaVectorDB, path=path):
            # Use the connection
            pass  # Automatic cleanup
    """
    connection = None
    try:
        connection = await connection_factory(**kwargs)
        resource_manager.register_resource(resource_type, connection)
        yield connection
    except Exception as e:
        resource_manager._stats[resource_type].connection_errors += 1
        logger.error(f"Failed to create {resource_type} connection: {e}")
        raise
    finally:
        if connection and cleanup_func:
            try:
                await cleanup_func(connection)
                resource_manager.unregister_resource(resource_type, connection)
            except Exception as e:
                resource_manager._stats[resource_type].cleanup_errors += 1
                logger.error(f"Error cleaning up {resource_type} connection: {e}")


@asynccontextmanager
async def pooled_connection(
    resource_type: str,
    pool_factory: Callable[..., Any],
    acquire_func: Callable[[Any], Any],
    release_func: Callable[[Any, Any], Any],
    **kwargs,
):
    """
    Async context manager for connection pool usage.

    Usage:
        async with pooled_connection("pgvector", create_pool, pool.acquire, pool.release):
            connection = await acquire_func(pool)
            # Use connection
    """
    pool = None
    connection = None
    try:
        pool = await pool_factory(**kwargs)
        resource_manager.register_resource(f"{resource_type}_pool", pool)

        connection = await acquire_func(pool)
        resource_manager.register_resource(f"{resource_type}_connection", connection)

        yield connection
    except Exception as e:
        resource_manager._stats[f"{resource_type}_connection"].connection_errors += 1
        logger.error(f"Failed to acquire {resource_type} connection: {e}")
        raise
    finally:
        if connection and pool:
            try:
                await release_func(pool, connection)
                resource_manager.unregister_resource(
                    f"{resource_type}_connection", connection
                )
            except Exception as e:
                resource_manager._stats[
                    f"{resource_type}_connection"
                ].cleanup_errors += 1
                logger.error(f"Error releasing {resource_type} connection: {e}")


class ConnectionPool:
    """Generic connection pool with automatic cleanup."""

    def __init__(
        self,
        factory: Callable[..., Any],
        cleanup: Callable[[Any], Any],
        max_size: int = 10,
        min_size: int = 1,
    ):
        self.factory = factory
        self.cleanup = cleanup
        self.max_size = max_size
        self.min_size = min_size
        self._pool: list[Any] = []
        self._lock = asyncio.Lock()
        self._created_count = 0

    async def acquire(self) -> Any:
        """Acquire a connection from the pool."""
        async with self._lock:
            if self._pool:
                return self._pool.pop()

            if self._created_count < self.max_size:
                self._created_count += 1
                return await self.factory()

            # Pool exhausted, create temporary connection
            logger.warning("Connection pool exhausted, creating temporary connection")
            return await self.factory()

    async def release(self, connection: Any) -> None:
        """Release a connection back to the pool."""
        async with self._lock:
            if len(self._pool) < self.max_size:
                self._pool.append(connection)
            else:
                # Pool full, cleanup connection
                await self.cleanup(connection)

    async def close(self) -> None:
        """Close all connections in the pool."""
        async with self._lock:
            for connection in self._pool:
                try:
                    await self.cleanup(connection)
                except Exception as e:
                    logger.error(f"Error closing pooled connection: {e}")
            self._pool.clear()
            self._created_count = 0


@asynccontextmanager
async def vector_db_connection(vector_db_type: str, **kwargs):
    """
    Context manager for vector database connections with automatic cleanup.

    Usage:
        async with vector_db_connection("faiss"):
            vdb = FaissVectorDB()
            # Use vdb
    """
    if vector_db_type == "faiss":
        from ..vectordb.faiss_db import FaissVectorDB

        vdb_class = FaissVectorDB
    elif vector_db_type == "chroma":
        from ..vectordb.chroma_db import ChromaVectorDB

        vdb_class = ChromaVectorDB
    elif vector_db_type == "pgvector":
        from ..vectordb.pgvector_db import PGVectorDB

        vdb_class = PGVectorDB
    else:
        raise ValueError(f"Unsupported vector database type: {vector_db_type}")

    async with managed_connection(
        f"vectordb_{vector_db_type}",
        vdb_class,
        cleanup_func=lambda vdb: vdb.close() if hasattr(vdb, "close") else None,
        **kwargs,
    ) as vdb:
        yield vdb


@asynccontextmanager
async def embedder_connection(embedder_type: str, **kwargs):
    """
    Context manager for embedder connections with automatic cleanup.

    Usage:
        async with embedder_connection("openai", model="text-embedding-3-small"):
            embedder = OpenAIEmbedder(**kwargs)
            # Use embedder
    """
    if embedder_type == "openai":
        from ..embedders.openai_embedder import OpenAIEmbedder

        embedder_class = OpenAIEmbedder
    elif embedder_type == "sentence_transformer":
        from ..embedders.sentence_transformer import SentenceTransformerEmbedder

        embedder_class = SentenceTransformerEmbedder
    else:
        raise ValueError(f"Unsupported embedder type: {embedder_type}")

    async with managed_connection(
        f"embedder_{embedder_type}",
        embedder_class,
        cleanup_func=lambda emb: emb.close() if hasattr(emb, "close") else None,
        **kwargs,
    ) as embedder:
        yield embedder


async def cleanup_all_resources() -> dict[str, Any]:
    """Cleanup all tracked resources and return final statistics."""
    logger.info("Starting resource cleanup")
    cleaned_count = await resource_manager.cleanup_stale_resources()
    stats = await resource_manager.get_stats()

    logger.info(f"Resource cleanup complete. Cleaned {cleaned_count} stale resources.")
    return stats


async def get_resource_stats() -> dict[str, Any]:
    """Get current resource usage statistics."""
    return await resource_manager.get_stats()
