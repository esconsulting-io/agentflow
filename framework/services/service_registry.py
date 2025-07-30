"""
A simple service registry for managing and accessing shared services.
"""
from typing import Dict, Any, TypeVar, Type, Optional

T = TypeVar('T')


class ServiceRegistry:
    """A simple service registry."""
    _services: Dict[str, Any] = {}

    @classmethod
    def register(cls, name: str, service: Any):
        """Register a service instance."""
        cls._services[name] = service

    @classmethod
    def get(cls, name: str, service_type: Optional[Type[T]] = None) -> T:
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
                f"Did you forget to call initialize_app()?"
            )
        return cls._services[name]

    @classmethod
    def has(cls, name: str) -> bool:
        """Check if a service is registered."""
        return name in cls._services

    @classmethod
    def all(cls) -> Dict[str, Any]:
        """Get all registered services."""
        return cls._services

    @classmethod
    def clear(cls):
        """Clear all services - useful for testing."""
        cls._services.clear() 