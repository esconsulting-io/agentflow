"""
Base client singleton for API clients.

This module provides a base class for implementing client singletons 
and decorators for registering client dependencies.
"""

import logging
import functools
from typing import Optional, TypeVar, Generic, Type, Dict, Any, Set

T = TypeVar('T')

class BaseClientSingleton(Generic[T]):
    """Base class for API client singletons.
    
    Provides common patterns for:
    - Lazy initialization
    - Connection management
    - Instance caching
    
    Args:
        client_class: The class type of the client being managed
        name: Optional name to register this client under
    """
    
    def __init__(self, client_class: Type[T], name: Optional[str] = None):
        self._client_class = client_class
        self._instance: Optional[T] = None
        self._is_initialized = False
        self._name = name or client_class.__name__.lower()
        self.logger = logging.getLogger(f"{self.__class__.__module__}.{self.__class__.__name__}")
    
    async def get_instance(self) -> Optional[T]:
        """Get the client instance, initializing if needed."""
        if not self._is_initialized:
            await self._initialize()
        return self._instance
    
    async def _initialize(self) -> None:
        """Initialize the client instance. Must be implemented by subclasses."""
        raise NotImplementedError("Subclasses must implement _initialize method")
    
    @property
    def name(self) -> str:
        """Get the registered name of this client."""
        return self._name
    
    @property
    def is_initialized(self) -> bool:
        """Check if client is initialized."""
        return self._is_initialized

# Registry to store client singletons and their dependencies
_client_registry: Dict[str, BaseClientSingleton] = {}
_tool_dependencies: Dict[str, Set[str]] = {}

def client(name: Optional[str] = None):
    """Decorator to register a client singleton class.
    
    Args:
        name: Optional name to register the client under
    """
    def decorator(cls):
        if not issubclass(cls, BaseClientSingleton):
            raise TypeError(f"Class {cls.__name__} is not a subclass of BaseClientSingleton")
        
        # Create singleton instance
        instance = cls()
        client_name = name or instance.name
        
        # Register in local registry
        _client_registry[client_name] = instance
        
        @functools.wraps(cls)
        def wrapper(*args, **kwargs):
            return instance
        
        return wrapper
    return decorator

def depends_on_client(client_name: str):
    """Decorator to register a tool's dependency on a client.
    
    Args:
        client_name: Name of the client this tool depends on
    """
    def decorator(func):
        # Get the tool name from the function
        tool_name = getattr(func, '__name__', str(func))
        
        # Register dependency
        if tool_name not in _tool_dependencies:
            _tool_dependencies[tool_name] = set()
        _tool_dependencies[tool_name].add(client_name)
        
        return func
    return decorator

async def get_client(name: str) -> Optional[Any]:
    """Get a client instance by name, initializing if needed."""
    if name not in _client_registry:
        raise ValueError(f"Client '{name}' not registered")
    
    return await _client_registry[name].get_instance()

# Only export what's needed by users of the framework
__all__ = ["BaseClientSingleton", "client", "depends_on_client", "get_client"] 