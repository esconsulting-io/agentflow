"""
Client Registry for managing service/API client singletons.

This registry allows tools and agents to register client dependencies and
initializes them in a centralized way, outside of the FastAPI lifespan.
"""

import logging
import asyncio
import inspect
import sys
from typing import Dict, Callable, Awaitable, Any, Optional, List, Set

logger = logging.getLogger(__name__)

# Store initialization functions and initialized clients
_client_initializers: Dict[str, Callable[[], Awaitable[Any]]] = {}
_initialized_clients: Dict[str, Any] = {}
_tool_dependencies: Dict[str, Set[str]] = {}
_initialization_lock = asyncio.Lock()
_is_initialized = False

def register_client_sync(
    name: str,
    init_func: Callable[[], Awaitable[Any]]
) -> None:
    """
    Register a client initialization function synchronously.
    
    This is a non-async version of register_client to be used during module import.
    
    Args:
        name: Unique identifier for the client
        init_func: Async function that initializes and returns the client
    """
    if name in _client_initializers:
        logging.getLogger(__name__).warning(f"Client '{name}' already registered, overwriting previous registration")
    
    _client_initializers[name] = init_func
    logging.getLogger(__name__).info(f"Registered client initializer (sync): {name}")

async def register_client(
    name: str, 
    init_func: Callable[[], Awaitable[Any]]
) -> None:
    """
    Register a client initialization function.
    
    Args:
        name: Unique identifier for the client
        init_func: Async function that initializes and returns the client
    """
    if name in _client_initializers:
        logger.warning(f"Client '{name}' already registered, overwriting previous registration")
    
    _client_initializers[name] = init_func
    logger.info(f"Registered client initializer: {name}")

def register_tool_dependency_sync(tool_name: str, client_name: str) -> None:
    """
    Register that a tool depends on a specific client (synchronously).
    
    This is a non-async version to be used during module import.
    
    Args:
        tool_name: Name of the tool
        client_name: Name of the client it depends on
    """
    if tool_name not in _tool_dependencies:
        _tool_dependencies[tool_name] = set()
    
    _tool_dependencies[tool_name].add(client_name)
    logging.getLogger(__name__).debug(f"Registered dependency (sync): tool '{tool_name}' depends on client '{client_name}'")

async def register_tool_dependency(tool_name: str, client_name: str) -> None:
    """
    Register that a tool depends on a specific client.
    
    Args:
        tool_name: Name of the tool
        client_name: Name of the client it depends on
    """
    if tool_name not in _tool_dependencies:
        _tool_dependencies[tool_name] = set()
    
    _tool_dependencies[tool_name].add(client_name)
    logger.debug(f"Registered dependency: tool '{tool_name}' depends on client '{client_name}'")

async def initialize_all_clients() -> bool:
    """
    Initialize all registered clients.
    
    Returns:
        bool: Whether all clients were successfully initialized
    """
    async with _initialization_lock:
        global _is_initialized
        if _is_initialized:
            logger.info("Clients already initialized, skipping")
            return True
            
        logger.info(f"Initializing {len(_client_initializers)} registered clients")
        success = True
        
        for name, init_func in _client_initializers.items():
            try:
                logger.info(f"Initializing client: {name}")
                _initialized_clients[name] = await init_func()
                if _initialized_clients[name] is None:
                    logger.error(f"Client '{name}' initialization returned None")
                    success = False
                else:
                    logger.info(f"Successfully initialized client: {name}")
            except Exception as e:
                logger.error(f"Failed to initialize client '{name}': {e}", exc_info=True)
                _initialized_clients[name] = None
                success = False
        
        _is_initialized = success
        return success

async def get_client(name: str) -> Any:
    """
    Get an initialized client, initializing it on first access if needed.
    
    Args:
        name: Name of the client to retrieve
        
    Returns:
        The initialized client or None if initialization failed
    """
    # If all clients haven't been initialized yet, do lazy initialization for this one
    if name not in _initialized_clients and name in _client_initializers:
        logger.info(f"Lazy initializing client: {name}")
        try:
            _initialized_clients[name] = await _client_initializers[name]()
            if _initialized_clients[name] is None:
                logger.error(f"Lazy initialization of client '{name}' returned None")
        except Exception as e:
            logger.error(f"Failed to lazy initialize client '{name}': {e}", exc_info=True)
            _initialized_clients[name] = None
    
    return _initialized_clients.get(name)

async def get_tool_dependencies(tool_name: str) -> Set[str]:
    """
    Get the set of client dependencies for a tool.
    
    Args:
        tool_name: Name of the tool
        
    Returns:
        Set of client names the tool depends on
    """
    return _tool_dependencies.get(tool_name, set())

async def initialize_clients_for_tools(tool_names: List[str]) -> bool:
    """
    Initialize only the clients needed by the specified tools.
    
    Args:
        tool_names: List of tool names to initialize clients for
        
    Returns:
        bool: Whether all required clients were successfully initialized
    """
    clients_to_initialize = set()
    for tool_name in tool_names:
        clients_to_initialize.update(await get_tool_dependencies(tool_name))
    
    if not clients_to_initialize:
        logger.info(f"No client dependencies found for tools: {tool_names}")
        return True
    
    logger.info(f"Initializing {len(clients_to_initialize)} clients for tools: {tool_names}")
    success = True
    
    for client_name in clients_to_initialize:
        if client_name in _client_initializers:
            client = await get_client(client_name)
            if client is None:
                success = False
    
    return success

# Only export the functions that users of the framework would need directly
# The registration functions are used internally by decorators
__all__ = [
    "get_client",
    "initialize_all_clients",
    "initialize_clients_for_tools"
] 