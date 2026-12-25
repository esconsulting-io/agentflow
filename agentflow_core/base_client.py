"""
Base client singleton for API clients.

This module provides a base class for implementing client singletons,
the canonical decorator for registering those singletons, and tool
metadata helpers for declaring client dependencies.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
import functools
import threading
from typing import Any, Generic, TypeVar, cast

from agentflow_core.observability.enhanced_logger import get_logger

T = TypeVar("T")
CLIENT_DEPENDENCIES_ATTR = "__agentflow_client_dependencies__"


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

    def __init__(self, client_class: type[T], name: str | None = None):
        self._instance: T | None = None
        self._is_initialized = False
        self._name = name or client_class.__name__.lower()
        self.logger = get_logger(f"{self.__class__.__module__}.{self.__class__.__name__}")

    async def get_instance(self) -> T | None:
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


# Registry to store client singletons.
# allow[ASYNC-3/module-global-state:import-time-registry]: filled by @client import and extension startup, under lock
_client_registry: dict[str, BaseClientSingleton] = {}
_client_registry_lock = threading.RLock()


def _normalize_client_names(client_names: str | Iterable[str]) -> tuple[str, ...]:
    if isinstance(client_names, str):
        client_names = (client_names,)
    normalized: list[str] = []
    seen: set[str] = set()
    for raw_name in client_names:
        if not isinstance(raw_name, str):
            raise TypeError(f"Client dependency names must be strings, got {type(raw_name).__name__}")
        name = raw_name.strip()
        if not name:
            raise ValueError("Client dependency names cannot be empty")
        if name not in seen:
            normalized.append(name)
            seen.add(name)
    return tuple(normalized)


def get_client_dependencies(target: Any) -> tuple[str, ...]:
    """Return client dependency names declared on a tool/function."""
    value = getattr(target, CLIENT_DEPENDENCIES_ATTR, ())
    if isinstance(value, str):
        return (value,)
    if not isinstance(value, Iterable):
        return ()
    return _normalize_client_names(value)


def set_client_dependencies(target: Any, client_names: str | Iterable[str]) -> tuple[str, ...]:
    """Attach client dependency metadata to a function, wrapper, or Tool instance."""
    incoming = _normalize_client_names(client_names)
    dependencies = _normalize_client_names((*get_client_dependencies(target), *incoming))
    setattr(target, CLIENT_DEPENDENCIES_ATTR, dependencies)

    tool_instance = getattr(target, "tool_instance", None)
    if tool_instance is not None and tool_instance is not target:
        setattr(tool_instance, CLIENT_DEPENDENCIES_ATTR, dependencies)
        if hasattr(tool_instance, "client_dependencies"):
            tool_instance.client_dependencies = dependencies

    if hasattr(target, "client_dependencies"):
        target.client_dependencies = dependencies

    return dependencies


def client(name: str | None = None):
    """Decorator to register a client singleton class.

    Args:
        name: Optional name to register the client under
    """

    def decorator(cls):
        if not issubclass(cls, BaseClientSingleton):
            raise TypeError(f"Class {cls.__name__} is not a subclass of BaseClientSingleton")

        # Create singleton instance. A registered subclass supplies its own client_class, so its constructor
        # takes no arguments; the base constructor's signature is not the subclass's.
        instance = cast(Callable[[], BaseClientSingleton[Any]], cls)()
        client_name = name or instance.name

        # Import-time built-ins preserve the historical last-import-wins
        # behavior. Explicit extension overrides are applied after discovery.
        register_client(client_name, instance, replace=True)

        @functools.wraps(cls)
        def wrapper(*_args, **_kwargs):
            return instance

        return wrapper

    return decorator


def register_client(
    name: str,
    singleton: BaseClientSingleton,
    *,
    replace: bool = False,
) -> None:
    """Register one typed client singleton under an exact dependency name."""
    normalized = _normalize_client_names((name,))[0]
    if not isinstance(singleton, BaseClientSingleton):
        raise TypeError("singleton must be a BaseClientSingleton")
    with _client_registry_lock:
        existing = _client_registry.get(normalized)
        if existing is singleton:
            return
        if existing is not None and not replace:
            raise ValueError(f"Client {normalized!r} is already registered")
        _client_registry[normalized] = singleton


def depends_on_client(client_name: str):
    """Declare that a tool needs a registered client singleton.

    The metadata is read by ``@tool`` when decorators are stacked in either order
    and is surfaced through tool metadata so SDKs/UIs can show required
    integrations without exposing credentials.
    """
    normalized = _normalize_client_names((client_name,))

    def decorator(func):
        set_client_dependencies(func, normalized)
        return func

    return decorator


async def get_client(name: str) -> Any | None:
    """Get a client instance by name, initializing if needed."""
    normalized = _normalize_client_names((name,))[0]
    with _client_registry_lock:
        singleton = _client_registry.get(normalized)
    if singleton is None:
        raise ValueError(f"Client {normalized!r} not registered")

    return await singleton.get_instance()


# Only export what's needed by users of the framework
__all__ = [
    "BaseClientSingleton",
    "CLIENT_DEPENDENCIES_ATTR",
    "client",
    "depends_on_client",
    "get_client",
    "get_client_dependencies",
    "register_client",
    "set_client_dependencies",
]
