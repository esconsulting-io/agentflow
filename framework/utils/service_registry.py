"""
A simple service registry for managing and accessing shared services.
"""

from collections.abc import Mapping
from typing import Any, TypeVar

T = TypeVar("T")


class ServiceRegistry:
    """A simple service registry."""

    _services: dict[str, Any] = {}

    @classmethod
    def register(cls, name: str, service: Any) -> None:
        """Register a service instance."""
        cls._services[name] = service

    @classmethod
    def get(cls, name: str, _service_type: type[T] | None = None) -> T:
        """
        Get a service instance by name.

        Args:
            name: Service name
            service_type: Optional type hint for better IDE support

        Returns:
            The registered service instance

        Raises:
            ValueError: If service not found
        """
        if name not in cls._services:
            raise ValueError(
                f"Service '{name}' not found. "
                f"Available services: {list(cls._services.keys())}. "
                f"Did you forget to call get_application()?"
            )
        return cls._services[name]

    @classmethod
    def has(cls, name: str) -> bool:
        """Check if a service is registered."""
        return name in cls._services

    @classmethod
    def all(cls) -> Mapping[str, Any]:
        """Get all registered services."""
        return cls._services

    @classmethod
    def clear(cls) -> None:
        """Clear all services - useful for testing."""
        cls._services.clear()
