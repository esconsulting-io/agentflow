from typing import Optional, Dict, Any, Callable, List, TYPE_CHECKING, Union, Type
import logging
import asyncio
import inspect
import re
from functools import wraps
from dataclasses import dataclass
from enum import Enum

# Use TYPE_CHECKING to avoid circular import issues with type hints
if TYPE_CHECKING:
    from .base_agent import BaseAgent

# Import framework registries/lists from the new location
from .registry import agent_registry, deferred_registrations
from prompts import get_system_prompt

logger = logging.getLogger(__name__)

class RetryStrategy(str, Enum):
    """Retry strategies for tools."""
    NONE = "none"
    SIMPLE = "simple"
    EXPONENTIAL_BACKOFF = "exponential_backoff"
    CONDITIONAL = "conditional"

@dataclass
class ToolMetadata:
    agent: List[str]  # List of agent names this tool is registered with
    name: str
    description: str
    tags: Optional[List[str]] = None
    group: Optional[str] = None
    
    # Retry configuration
    max_retries: Optional[int] = None
    retry_strategy: Optional[RetryStrategy] = None
    retry_delay: Optional[float] = None
    backoff_factor: Optional[float] = None
    retry_on_exceptions: Optional[List[Type[Exception]]] = None
    max_retry_time: Optional[float] = None
    
    # Examples and parameter descriptions
    examples: Optional[List[Dict[str, Any]]] = None
    param_descriptions: Optional[Dict[str, str]] = None

def extract_examples_from_docstring(docstring: str) -> List[Dict[str, Any]]:
    """
    Extract examples from a docstring.
    
    Looks for sections marked with "Examples:" and parses the code blocks that follow.
    """
    if not docstring:
        return []
    
    examples = []
    # Find the Examples section
    match = re.search(r'Examples?:(.*?)(?:$|(?:\n\s*\n)|\Z)', docstring, re.DOTALL)
    if not match:
        return []
    
    examples_text = match.group(1).strip()
    
    # Parse examples in doctest format (>>> followed by code)
    doctest_examples = re.findall(r'>>>(.+?)\n(.+?)(?=\n>>>|\Z)', examples_text, re.DOTALL)
    for input_code, output_code in doctest_examples:
        try:
            # Clean and parse the input
            input_code = input_code.strip()
            func_match = re.match(r'([a-zA-Z0-9_]+)\((.*)\)', input_code)
            if func_match:
                func_name = func_match.group(1)
                params_str = func_match.group(2)
                
                # Parse parameters
                # This is a simplified parser and may not handle all cases correctly
                # For complex parameter parsing, consider using ast.parse
                params = {}
                if params_str:
                    # Handle keyword arguments
                    if '=' in params_str:
                        for param in params_str.split(','):
                            if '=' in param:
                                key, value = param.split('=', 1)
                                params[key.strip()] = eval(value.strip())
                            else:
                                # Positional arguments not supported in this simple parser
                                pass
                    else:
                        # Handle positional arguments (very simplified)
                        # This doesn't handle complex types correctly
                        args = params_str.split(',')
                        for i, arg in enumerate(args):
                            params[f"arg{i}"] = eval(arg.strip())
            
                # Parse the output
                output = eval(output_code.strip())
                
                examples.append({
                    "input": params,
                    "output": output
                })
        except Exception as e:
            logger.warning(f"Failed to parse example: {e}")
            continue
    
    return examples

def extract_param_descriptions(docstring: str) -> Dict[str, str]:
    """
    Extract parameter descriptions from a docstring.
    
    Supports several docstring formats including Google style, NumPy style, and reST.
    """
    if not docstring:
        return {}
    
    param_descriptions = {}
    
    # Check for Google style docstrings
    args_match = re.search(r'Args:(.*?)(?:$|(?:\n\s*\n)|\Z|Returns:|\n\s*Yields:|\n\s*Raises:)', docstring, re.DOTALL)
    if args_match:
        args_text = args_match.group(1)
        param_matches = re.findall(r'(\w+)(?:\s*\(.+?\))?:(.*?)(?=$|(?:\n\s+\w+(?:\s*\(.+?\))?:))', args_text, re.DOTALL)
        for param_name, description in param_matches:
            param_descriptions[param_name] = description.strip()
        return param_descriptions
    
    # Check for reST style docstrings
    rest_matches = re.findall(r':param\s+(\w+):(.*?)(?=$|(?:\n\s*:param)|\n\s*:type|\n\s*:return:)', docstring, re.DOTALL)
    if rest_matches:
        for param_name, description in rest_matches:
            param_descriptions[param_name] = description.strip()
        return param_descriptions
    
    # Check for NumPy style docstrings
    np_match = re.search(r'Parameters\n-+\n(.*?)(?:\n\n|\Z|Returns\n-+)', docstring, re.DOTALL)
    if np_match:
        params_text = np_match.group(1)
        param_blocks = re.split(r'\n\s*', params_text)
        current_param = None
        current_desc = []
        
        for block in param_blocks:
            param_match = re.match(r'(\w+)(?:\s*:\s*(.+))?', block)
            if param_match:
                # Save previous parameter if any
                if current_param and current_desc:
                    param_descriptions[current_param] = ' '.join(current_desc).strip()
                
                # Start new parameter
                current_param = param_match.group(1)
                current_desc = []
                if param_match.group(2):
                    current_desc.append(param_match.group(2))
            elif current_param:
                current_desc.append(block)
        
        # Save last parameter
        if current_param and current_desc:
            param_descriptions[current_param] = ' '.join(current_desc).strip()
    
    return param_descriptions

def tool(
    agent: Union['BaseAgent', str, None] = None, # Agent instance or agent name (string)
    name: Optional[str] = None,
    description: Optional[str] = None,
    tags: Optional[List[str]] = None,
    group: Optional[str] = None,
    
    # Retry configuration
    max_retries: Optional[int] = None,
    retry_strategy: Optional[Union[RetryStrategy, str]] = None,
    retry_delay: Optional[float] = None,
    backoff_factor: Optional[float] = None,
    retry_on_exceptions: Optional[List[Type[Exception]]] = None,
    max_retry_time: Optional[float] = None,
    
    # Examples
    examples: Optional[List[Dict[str, Any]]] = None,
) -> Callable:
    """
    Decorator to register an async or sync function as a tool.
    Registers directly if an agent instance is passed.
    Defers registration if an agent name (string) is passed.
    Raises error if agent type is invalid.
    
    Args:
        agent: Agent instance or name to register the tool with
        name: Custom name for the tool (defaults to function name)
        description: Custom description (defaults to function docstring)
        tags: List of tags for categorizing the tool
        group: Group name for the tool
        
        # Retry configuration
        max_retries: Maximum number of retry attempts (default: 1)
        retry_strategy: Strategy for retries (none, simple, exponential_backoff, conditional)
        retry_delay: Initial delay between retries in seconds (default: 0.5)
        backoff_factor: Multiplier for increasing delay with each retry (default: 2.0)
        retry_on_exceptions: List of exception types that should trigger retries
        max_retry_time: Maximum total time to spend on retries in seconds
        
        # Examples
        examples: List of example input/output pairs for the tool
    
    Returns:
        Decorated function
    """
    # Convert string to enum if needed
    if isinstance(retry_strategy, str):
        try:
            retry_strategy = RetryStrategy(retry_strategy.lower())
        except ValueError:
            logger.warning(f"Invalid retry_strategy '{retry_strategy}'. Using default.")
            retry_strategy = None

    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        if not asyncio.iscoroutinefunction(func):
            logger.warning(f"Tool function '{func.__name__}' is not async. Consider making it async.")

        tool_name = name or func.__name__
        docstring = inspect.getdoc(func) or ""
        tool_description = description or docstring or f"Tool '{tool_name}'"
        
        # Extract examples from docstring if not provided explicitly
        tool_examples = examples or []
        if not tool_examples and docstring:
            extracted_examples = extract_examples_from_docstring(docstring)
            if extracted_examples:
                tool_examples = extracted_examples
        
        # Extract parameter descriptions from docstring
        param_descriptions = extract_param_descriptions(docstring)
        
        registration_args = {
            "func": func,
            "name": tool_name,
            "description": tool_description,
            "tags": tags,
            "group": group,
            "max_retries": max_retries,
            "retry_strategy": retry_strategy,
            "retry_delay": retry_delay,
            "backoff_factor": backoff_factor,
            "retry_on_exceptions": retry_on_exceptions,
            "max_retry_time": max_retry_time,
            "examples": tool_examples,
            "param_descriptions": param_descriptions,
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
            max_retries=max_retries,
            retry_strategy=retry_strategy,
            retry_delay=retry_delay,
            backoff_factor=backoff_factor,
            retry_on_exceptions=retry_on_exceptions,
            max_retry_time=max_retry_time,
            examples=tool_examples,
            param_descriptions=param_descriptions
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
    description: Optional[str] = None,
    system_prompt: Optional[str] = None,
    llm_config: Optional[Dict[str, Any]] = None,
    examples: Optional[List[Dict[str, Any]]] = None,
) -> Callable:
    """Decorator to configure an agent class.
    
    Stores configuration on the class for later use during instantiation.
    Ensures the decorated class inherits from BaseAgent.
    
    Args:
        name: Name of the agent
        description: Description of the agent's capabilities
        system_prompt: System prompt for the agent
        llm_config: Configuration for the LLM (model, temperature, etc.)
        examples: List of example interactions showing how the agent should behave
    
    Returns:
        Decorated class
    """
    def decorator(cls):
        from .base_agent import BaseAgent # Local import for check
        if not issubclass(cls, BaseAgent):
             raise TypeError(f"Class '{cls.__name__}' must inherit from BaseAgent.")
             
        cls._agent_config = {
            "name": name,
            "description": description,
            "system_prompt": system_prompt,
            "llm_config": llm_config,
            "examples": examples,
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
            # Only pass parameters that BaseAgent.__init__ accepts
            # Generate system prompt if not provided explicitly
            system_prompt = config.get("system_prompt")
            if not system_prompt:
                system_prompt = get_system_prompt(
                    agent_type=config.get("name"),
                    examples=config.get("examples")
                )
                logger.debug(f"Generated system prompt for agent '{sub_agent_name}'")
                
            sub_agent_instance = cls(
                 name=config.get("name"), 
                 system_prompt=system_prompt, 
                 llm_config=config.get("llm_config"),
                 examples=config.get("examples"),
                 llm_service=llm_service_to_pass # Pass the service
            )
            logger.info(f"Instantiated sub-agent '{sub_agent_name}' for registration.")
            
            # --- ADD SUB-AGENT TO REGISTRY - CORRECT LOCATION --- 
            from .registry import agent_registry # Import registry locally
            if sub_agent_name in agent_registry:
                logger.warning(f"Agent '{sub_agent_name}' already exists in registry. Overwriting.")
            agent_registry[sub_agent_name] = sub_agent_instance
            logger.info(f"Added agent instance '{sub_agent_name}' to central agent_registry.")
            # --- END REGISTRY ADDITION ---
            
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
             
             # Add tracer logging for sub-agent request
             from .request_tracer import get_tracer
             tracer = get_tracer()
             
             # Log the request being sent to the sub-agent
             tracer.log(
                 event="Master agent calling sub-agent",
                 data={
                     "sub_agent_name": sub_agent_name,
                     "message": message,
                     "master_agent": master_agent.name
                 },
                 agent=master_agent.name,
                 level="INFO"
             )
             
             # Assuming the run method takes a message and returns a result
             # It should handle its own internal conversation logic
             logger.info(f"Master agent calling sub-agent tool '{sub_agent_name}'...")
             
             # IMPORTANT: Always use non-streaming mode for sub-agent calls to avoid chunk parsing issues
             if asyncio.iscoroutinefunction(sub_agent_instance.run):
                 # Force stream=False to avoid chunk parsing issues with tool calls
                 result = await sub_agent_instance.run(message=message, stream=False)
                 
                 # Log the response from the sub-agent
                 tracer.log(
                     event="Sub-agent response received",
                     data={
                         "sub_agent_name": sub_agent_name,
                         "result_type": type(result).__name__,
                         "master_agent": master_agent.name
                     },
                     agent=master_agent.name,
                     level="INFO"
                 )
                 
                 return result
             else:
                 # Handle synchronous run method if necessary, maybe via to_thread
                 logger.warning(f"Sub-agent '{sub_agent_name}'.run method is synchronous. Consider making it async.")
                 # Use asyncio.to_thread for sync methods called from async
                 try:
                     # Force stream=False for synchronous run methods too
                     result = await asyncio.to_thread(sub_agent_instance.run, message=message, stream=False)
                     
                     # Log the response from the sub-agent (sync case)
                     tracer.log(
                         event="Sub-agent response received (sync)",
                         data={
                             "sub_agent_name": sub_agent_name,
                             "result_type": type(result).__name__,
                             "master_agent": master_agent.name
                         },
                         agent=master_agent.name,
                         level="INFO"
                     )
                     
                     return result
                 except Exception as run_e:
                      logger.error(f"Error executing synchronous run method for sub-agent '{sub_agent_name}' via asyncio.to_thread: {run_e}", exc_info=True)
                      
                      # Log the error
                      tracer.log(
                          event="Sub-agent error",
                          data={
                              "sub_agent_name": sub_agent_name,
                              "error": str(run_e),
                              "master_agent": master_agent.name
                          },
                          agent=master_agent.name,
                          level="ERROR"
                      )
                      
                      # Return an error structure?
                      return {"error": f"Failed to run sub-agent {sub_agent_name}: {run_e}"}

        # 4. Register the wrapper function as a tool on the master agent
        sub_agent_tool_description = config.get("description") or f"Delegates tasks to the {sub_agent_name}. Use this for tasks related to {sub_agent_name}'s capabilities."
        try:
            master_agent.register_tool(
                func=sub_agent_tool_wrapper,
                name=sub_agent_name, 
                description=sub_agent_tool_description,
                group="SubAgents",
                # Add param_descriptions for the wrapper
                param_descriptions={
                    "message": "The user's specific request, question, or task to be handled by the specialized sub-agent. Formulate the complete query or instruction for the sub-agent here."
                }
            )
            logger.info(f"Registered sub-agent '{sub_agent_name}' as a tool on master agent '{master_agent.name}'")
        except Exception as e:
            logger.error(f"Failed to register sub-agent '{sub_agent_name}' as a tool: {e}", exc_info=True)
            raise 
            
        return cls
    return decorator