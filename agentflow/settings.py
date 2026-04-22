"""
AgentFlow SDK Settings

System settings management.
"""

from __future__ import annotations

from typing import Any

from agentflow.client import Client
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


class Settings:
    """
    SDK interface for AgentFlow settings.

    Settings are key-value configuration dicts. All operations are class-level
    since settings are global singleton state on the server.

    Example:
        import agentflow as af

        af.Client(endpoint="http://localhost:8000")

        # Get current settings
        current = await af.Settings.get()

        # Update settings (deep merge)
        await af.Settings.update({"llm": {"temperature": 0.7}})

        # Reset to defaults
        await af.Settings.reset()

        # Get default values
        defaults = await af.Settings.get_defaults()
    """

    @classmethod
    async def get(cls, client: Client | None = None) -> dict[str, Any]:
        """
        Get the current merged settings.

        Args:
            client: HTTP client (uses global client if not provided)

        Returns:
            Settings dict
        """
        client = client or Client.get_instance()
        return await client.get("/api/v1/settings")

    @classmethod
    async def get_defaults(cls, client: Client | None = None) -> dict[str, Any]:
        """
        Get the default settings.

        Args:
            client: HTTP client (uses global client if not provided)

        Returns:
            Default settings dict
        """
        client = client or Client.get_instance()
        return await client.get("/api/v1/settings/defaults")

    @classmethod
    async def update(
        cls,
        settings: dict[str, Any],
        client: Client | None = None,
    ) -> dict[str, Any]:
        """
        Update settings (deep merge with existing).

        Args:
            settings: Settings to merge
            client: HTTP client (uses global client if not provided)

        Returns:
            Updated settings dict
        """
        client = client or Client.get_instance()
        response = await client.patch("/api/v1/settings", settings)
        logger.info("Updated settings")
        return response

    @classmethod
    async def reset(cls, client: Client | None = None) -> dict[str, Any]:
        """
        Reset all settings to defaults.

        Args:
            client: HTTP client (uses global client if not provided)

        Returns:
            Reset settings dict
        """
        client = client or Client.get_instance()
        response = await client.post("/api/v1/settings/reset")
        logger.info("Reset settings to defaults")
        return response
