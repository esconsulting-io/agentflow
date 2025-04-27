from typing import Optional, Dict, Any, Callable, List, TYPE_CHECKING, Union
import logging
import asyncio
import inspect
from functools import wraps
from dataclasses import dataclass

# Use TYPE_CHECKING to avoid circular import issues with type hints
if TYPE_CHECKING:
    from .base_agent import BaseAgent

# Import framework registries/lists from the new location
from .registry import agent_registry, deferred_registrations 

logger = logging.getLogger(__name__)

@dataclass
class ToolMetadata:
    agent: List[str]  # List of agent names this tool is registered with
    name: str
    description: str
    tags: Optional[List[str]] = None
    group: Optional[str] = None
    max_retries: Optional[int] = None

def tool(
    agent: Union['BaseAgent', str, None] = None, # Agent instance or agent name (string)
    name: Optional[str] = None,
    description: Optional[str] = None,
    tags: Optional[List[str]] = None,
    group: Optional[str] = None,
    max_retries: Optional[int] = None,
) -> Callable:
    """
    Decorator to register an async or sync function as a tool.
    Registers directly if an agent instance is passed.
    Defers registration if an agent name (string) is passed.
    Raises error if agent type is invalid.
    """
    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        if not asyncio.iscoroutinefunction(func):
            logger.warning(f"Tool function '{func.__name__}' is not async. Consider making it async.")

        tool_name = name or func.__name__
        tool_description = description or inspect.getdoc(func) or f"Tool '{tool_name}'"

        registration_args = {
            "func": func,
            "name": tool_name,
            "description": tool_description,
            "tags": tags,
            "group": group,
            "max_retries": max_retries,
        }

        target_agent_instance: Optional['BaseAgent'] = None

        # Import BaseAgent locally for isinstance check
        from .base_agent import BaseAgent 

        # Store metadata on the function
        agent_name = "MasterAgent" if agent is None else agent.name if isinstance(agent, BaseAgent) else agent
        func.__tool_metadata__ = ToolMetadata(
            agent=[agent_name],
            name=tool_name,
            description=tool_description,
            tags=tags,
            group=group,
            max_retries=max_retries
        )

        if isinstance(agent, BaseAgent):
            # Direct registration
            target_agent_instance = agent
            logger.debug(f"Processing direct registration for '{tool_name}' to agent '{target_agent_instance.name}'")
            try:
                target_agent_instance.register_tool(**registration_args)
                logger.debug(f"Registered '{tool_name}' directly to agent '{target_agent_instance.name}'")
            except Exception as e:
                logger.error(f"Failed direct registration for tool '{tool_name}': {e}", exc_info=True)
        
        elif isinstance(agent, str):
            # Deferred registration
            target_agent_name = agent
            logger.debug(f"Processing deferred registration for '{tool_name}' targeting agent name '{target_agent_name}'")
            registration_args["target_agent_name"] = target_agent_name
            deferred_registrations.append(registration_args)
            logger.debug(f"Added '{tool_name}' to deferred list for '{target_agent_name}'")
        
        elif agent is not None: # Check if agent is provided but not instance or str
            logger.error(f"Invalid type for 'agent' argument in @tool for '{tool_name}': {type(agent)}. Tool not registered.")
            
        # If agent is None, do nothing (tool is not registered by decorator)
        # This requires manual registration elsewhere if needed.
            
        return func # Return original function

    return decorator

def agent(
    name: str,
    system_prompt: Optional[str] = None,
    llm_config: Optional[Dict[str, Any]] = None,
) -> Callable:
    """Decorator to configure an agent class.
    
    Stores configuration on the class for later use during instantiation.
    Ensures the decorated class inherits from BaseAgent.
    """
    def decorator(cls):
        from .base_agent import BaseAgent # Local import for check
        if not issubclass(cls, BaseAgent):
             raise TypeError(f"Class '{cls.__name__}' must inherit from BaseAgent.")
             
        cls._agent_config = {
            "name": name,
            "system_prompt": system_prompt,
            "llm_config": llm_config,
        }
        logger.debug(f"Configured agent class '{cls.__name__}': {cls._agent_config}")
        return cls
    return decorator

# Placeholder for @register_agent decorator
def register_agent(master_agent: 'BaseAgent') -> Callable:
    """Decorator to register a sub-agent class with a master agent.
    
    Instantiates the decorated class (which should inherit from BaseAgent
    and be decorated with @agent) and registers it as a callable tool
    on the master_agent.
    """
    from .base_agent import BaseAgent # Import inside function for runtime check
    import asyncio 

    if not isinstance(master_agent, BaseAgent):
         raise TypeError("The 'master_agent' argument must be an instance of BaseAgent.")
         
    # Get the llm_service from the master agent instance
    llm_service_to_pass = master_agent.llm_service
    if llm_service_to_pass is None:
         # Handle case where master agent somehow doesn't have a service
         # This shouldn't happen with current BaseAgent init, but defensive check
         raise ValueError("Master agent provided to @register_agent does not have an llm_service initialized.")
         
    def decorator(cls):
        from .base_agent import BaseAgent # Import again inside inner function
        # Check if the class has been configured by @agent
        if not hasattr(cls, '_agent_config'):
            raise TypeError(f"Class '{cls.__name__}' must be decorated with @agent before @register_agent.")
        
        # Check if it inherits from BaseAgent (redundant if @agent checked, but safe)
        if not issubclass(cls, BaseAgent):
             raise TypeError(f"Class '{cls.__name__}' must inherit from BaseAgent to be registered.")

        # 1. Get config stored by @agent
        config = cls._agent_config
        sub_agent_name = config.get("name", cls.__name__)
        
        # 2. Instantiate the sub-agent
        # Assuming the class __init__ doesn't require arguments beyond config, 
        # or that BaseAgent.__init__ handles the config appropriately.
        try:
            # Pass config items AND the master's llm_service
            sub_agent_instance = cls(
                 name=config.get("name"), 
                 system_prompt=config.get("system_prompt"), 
                 llm_config=config.get("llm_config"),
                 llm_service=llm_service_to_pass # Pass the service
            )
            logger.info(f"Instantiated sub-agent '{sub_agent_name}' for registration.")
        except Exception as e:
            logger.error(f"Failed to instantiate sub-agent class '{cls.__name__}': {e}", exc_info=True)
            raise # Fail registration if instantiation fails
        
        # 3. Create a wrapper function to make the sub-agent callable as a tool
        # This assumes the sub-agent has a primary method, e.g., 'run' or 'process'
        # We'll assume a standard method name like 'run' for now.
        # This wrapper needs to be async.
        async def sub_agent_tool_wrapper(message: str) -> Any:
             # Define the primary interaction method here. Adjust if needed.
             if not hasattr(sub_agent_instance, "run") or not callable(getattr(sub_agent_instance, "run")):
                  raise NotImplementedError(f"Sub-agent '{sub_agent_name}' does not have a callable 'run' method.")
             
             # Assuming the run method takes a message and returns a result
             # It should handle its own internal conversation logic
             logger.info(f"Master agent calling sub-agent tool '{sub_agent_name}'...")
             # The run method should ideally be async
             if asyncio.iscoroutinefunction(sub_agent_instance.run):
                 return await sub_agent_instance.run(message=message)
             else:
                 # Handle synchronous run method if necessary, maybe via to_thread
                 logger.warning(f"Sub-agent '{sub_agent_name}'.run method is synchronous. Consider making it async.")
                 # Use asyncio.to_thread for sync methods called from async
                 try:
                     return await asyncio.to_thread(sub_agent_instance.run, message=message)
                 except Exception as run_e:
                      logger.error(f"Error executing synchronous run method for sub-agent '{sub_agent_name}' via asyncio.to_thread: {run_e}", exc_info=True)
                      # Return an error structure?
                      return {"error": f"Failed to run sub-agent {sub_agent_name}: {run_e}"}

        # 4. Register the wrapper function as a tool on the master agent
        sub_agent_tool_description = f"Delegates tasks to the {sub_agent_name}. Use this for tasks related to {sub_agent_name}'s capabilities."
        # Use the sub-agent's name as the tool name
        # Consider adding specific tags/groups if needed
        try:
            master_agent.register_tool(
                func=sub_agent_tool_wrapper,
                name=sub_agent_name, # Tool name is the sub-agent name
                description=sub_agent_tool_description,
                group="SubAgents", # Assign to a specific group
                # Tags could potentially come from the sub-agent config?
            )
            logger.info(f"Registered sub-agent '{sub_agent_name}' as a tool on master agent '{master_agent.name}'")
        except Exception as e:
            logger.error(f"Failed to register sub-agent '{sub_agent_name}' as a tool: {e}", exc_info=True)
            raise # Fail registration
            
        # Return the original class, registration is done
        return cls
    return decorator