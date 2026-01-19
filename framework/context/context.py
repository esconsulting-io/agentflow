"""
Main prompt context manager for variable resolution.

Provides a unified interface for accessing user and Salesforce context
data in agent prompts, with lazy loading and caching.
"""

import asyncio
from typing import Any

from framework.context.models import SalesforceContext, UserContext
from framework.context.salesforce import (
    load_salesforce_context,
)
from framework.context.user import load_user_context
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


class PromptContext:
    """
    Global context object for prompt variable resolution.

    Lazily loads and caches all context data for low-latency responses.
    Supports both sync (for import-time f-strings) and async (for runtime) access.

    Usage (Sync - import time):
        from framework.context import context

        # In agent prompt definition (uses cached defaults):
        prompt = f"User: {context.user.name} ({context.user.role})"

    Usage (Async - runtime):
        from framework.context import context

        # In agent initialization:
        await context.load_async()  # Fetches real data
        prompt = f"User: {context.user.name}"  # Now has real data

    Attributes:
        user: User-specific context (name, role, email)
        salesforce: Salesforce-specific context (org, accounts, mappings)
    """

    def __init__(self, user_id: str | None = None):
        """
        Initialize context with optional user ID.

        Args:
            user_id: User ID for loading user-specific context
        """
        self._user_id = user_id
        self._cache: dict[str, Any] = {}
        self._loading_locks: dict[str, asyncio.Lock] = {}

    @property
    def user(self) -> UserContext:
        """
        Get user context.

        No synchronous defaults/fallbacks: call load_async() first.

        Returns:
            UserContext with name, role, email
        """
        if "user" not in self._cache:
            raise RuntimeError("User context not loaded; call await context.load_async() first")
        return self._cache["user"]

    @property
    def salesforce(self) -> SalesforceContext:
        """
        Get Salesforce context.

        No synchronous defaults/fallbacks: call load_async() first.

        Returns:
            SalesforceContext with org, accounts, ARR, mappings
        """
        if "salesforce" not in self._cache:
            raise RuntimeError(
                "Salesforce context not loaded; call await context.load_async() first"
            )
        return self._cache["salesforce"]

    async def load_async(self) -> None:
        """
        Pre-load all context data asynchronously from real sources.

        This fetches data from Salesforce tools and caches it for later
        property access. Should be called during agent initialization
        to populate prompts with real data.

        Example:
            context = PromptContext(user_id="123")
            await context.load_async()  # Fetches real data
            # Now context.user and context.salesforce have real values
        """
        try:
            # Load both in parallel
            user_task = asyncio.create_task(self._load_user_async())
            salesforce_task = asyncio.create_task(self._load_salesforce_async())

            await asyncio.gather(user_task, salesforce_task, return_exceptions=True)

        except Exception as e:
            logger.debug(f"Error during async context loading: {e}")

    async def _load_user_async(self) -> None:
        """Load user context with locking to prevent duplicate fetches."""
        key = "user"

        # Return if already cached
        if key in self._cache:
            return

        # Prevent duplicate concurrent loads
        if key not in self._loading_locks:
            self._loading_locks[key] = asyncio.Lock()

        async with self._loading_locks[key]:
            # Double-check after acquiring lock
            if key in self._cache:
                return

            result = await load_user_context(self._user_id)
            self._cache[key] = result

    async def _load_salesforce_async(self) -> None:
        """Load Salesforce context with locking to prevent duplicate fetches."""
        key = "salesforce"

        # Return if already cached
        if key in self._cache:
            return

        # Prevent duplicate concurrent loads
        if key not in self._loading_locks:
            self._loading_locks[key] = asyncio.Lock()

        async with self._loading_locks[key]:
            # Double-check after acquiring lock
            if key in self._cache:
                return

            result = await load_salesforce_context(self._user_id)
            self._cache[key] = result

    def clear_cache(self) -> None:
        """Clear all cached context data."""
        self._cache.clear()


# Global context instance for simple usage
context = PromptContext()


def create_context(user_id: str | None = None) -> PromptContext:
    """
    Create a new context instance for a specific user/request.

    Use this when you need user-specific context or want to isolate
    context for a specific request.

    Args:
        user_id: User ID for loading user-specific context

    Returns:
        New PromptContext instance

    Example:
        # Per-request context
        ctx = create_context(user_id="user123")
        await ctx.load_async()
        prompt = f"User: {ctx.user.name}"
    """
    return PromptContext(user_id=user_id)

