"""
Simple service registry for dependency injection.
initialization and stored as explicit properties.
"""
from typing import Dict, Any, TypeVar, Type, Optional

T = TypeVar('T')


class ServiceRegistry:
    """
    Simple service registry - holds service instances for dependency injection.
    """
    _services: Dict[str, Any] = {}
    
    @classmethod
    def register(cls, name: str, service: Any) -> None:
        """Register a service instance."""
        cls._services[name] = service
    
    @classmethod
    def get(cls, name: str, service_type: Optional[Type[T]] = None) -> T:
        """
        Get a service by name.
        
        Args:
            name: Service name
            service_type: Optional type hint for better IDE support
            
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
    def clear(cls) -> None:
        """Clear all services - useful for testing."""
        cls._services.clear()
    
    @classmethod
    def get_all(cls) -> Dict[str, Any]:
        """Get all registered services - useful for debugging."""
        return cls._services.copy()


# Convenience functions
def register_service(name: str, service: Any) -> None:
    """Register a service."""
    ServiceRegistry.register(name, service)


def get_service(name: str, service_type: Optional[Type[T]] = None) -> T:
    """Get a service."""
    return ServiceRegistry.get(name, service_type)
