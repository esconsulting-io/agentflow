# agent-server/core/bootstrap.py
import asyncio
import importlib
import logging
import os
import pkgutil
from typing import Any, Optional

# Import necessary components from framework and registry
from framework.registry import agent_registry, deferred_registrations
from framework import BaseAgent # For type hinting
from framework import ToolManager
from framework.base_agent import BaseAgent
from framework.base_tool import BaseTool
from framework.call_tracker import CallTracker
from framework.llm_service import LLMService
from prompts import get_system_prompt

# Import foundational instances and names directly from .config
from .config import (
    settings,
    master_agent,          # Import directly
    llm_service,           # Import directly
    call_tracker,          # Import directly
    MASTER_AGENT_NAME,     # Import directly
    # DEFAULT_AGENT_LLM_CONFIG, # If needed for sub-agents, import directly
)

# Import Pydantic components needed for dynamic schema
from pydantic import BaseModel, Field, create_model

from framework.enhanced_logger import get_logger # ADD THIS IMPORT

# logger = logging.getLogger(__name__) # REPLACE THIS
logger = get_logger() # WITH THIS, to use the enhanced logger

# --- Master Agent Registration (using instance from core.config) ---
if master_agent:
    # The name of master_agent instance is set during its __init__ based on @agent decorator
    # which uses MASTER_AGENT_NAME from config.
    # We confirm it's the one we expect.
    if master_agent.name == MASTER_AGENT_NAME:
        agent_registry[master_agent.name] = master_agent
        logger.info(f"Registered master agent '{master_agent.name}' (from core.config) into agent_registry.")
    else:
        logger.error(f"Master agent name mismatch! Instance has name '{master_agent.name}', config expects '{MASTER_AGENT_NAME}'. NOT REGISTERING.")
else:
    logger.critical("Master agent (from core.config) is None at bootstrap time. Cannot register master agent.")


def load_agents():
    """Dynamically load all agent modules from the agents package.
    This ensures that @agent and @register_agent decorators run.
    """
    try:
        import agents  # Import the package

        agents_path = os.path.dirname(agents.__file__)
        logger.info(f"Scanning for agents in: {agents_path}")

        # Iterate through modules in the agents directory
        for _, name, _ in pkgutil.iter_modules([agents_path]):
            if name not in ["__init__", "master_agent"]:  # Skip init AND master_agent module itself
                try:
                    module_name = f"agents.{name}"
                    logger.debug(f"Attempting to import agent module: {module_name}")
                    importlib.import_module(module_name)
                    logger.info(f"Loaded agent module: {module_name}")
                except Exception as e:
                    logger.error(f"Failed to load agent module {module_name}: {e}", exc_info=True)

    except ImportError:
        logger.warning("'agents' package not found or error during import.")
    except Exception:
        logger.exception("Unexpected error during load_agents execution.")


def load_tools():
    """Dynamically load all tool modules from the tools package and its subdirectories.
    This ensures that @tool decorators run and register tools with the agent instances.
    """
    try:
        import tools

        tools_path = os.path.dirname(tools.__file__)
        logger.info(f"Scanning for tools in: {tools_path}")

        # Load modules from the main tools directory
        for _, name, _ in pkgutil.iter_modules([tools_path]):
            if name not in ["mcp", "__init__"]:  # Skip mcp and __init__
                try:
                    module_name = f"tools.{name}"
                    logger.debug(f"Attempting to import module: {module_name}")
                    importlib.import_module(module_name)
                    logger.info(f"Loaded tool module: {module_name}")
                except Exception as e:
                    logger.error(
                        f"Failed to load tool module {module_name}: {e}", exc_info=True
                    )

        # Load modules from subdirectories
        for item in os.listdir(tools_path):
            subdir_path = os.path.join(tools_path, item)
            if os.path.isdir(subdir_path) and not item.startswith("__"):
                init_path = os.path.join(subdir_path, "__init__.py")
                if os.path.exists(init_path):
                    try:
                        package_name = f"tools.{item}"
                        logger.debug(f"Attempting to import package: {package_name}")
                        importlib.import_module(
                            package_name
                        )  # Import the package itself first
                        logger.info(f"Loaded tool package: {package_name}")

                        for _, name, _ in pkgutil.iter_modules([subdir_path]):
                            if name not in [
                                "__init__",
                                "client_singleton",
                            ]:  # Avoid re-importing __init__ or singleton
                                try:
                                    module_name = f"tools.{item}.{name}"
                                    logger.debug(
                                        f"Attempting to import sub-module: {module_name}"
                                    )
                                    importlib.import_module(module_name)
                                    logger.info(
                                        f"Loaded tool sub-module: {module_name}"
                                    )
                                except Exception as e:
                                    logger.error(
                                        f"Failed to load tool sub-module {module_name}: {e}",
                                        exc_info=True,
                                    )
                    except Exception as e:
                        logger.error(
                            f"Failed to load tool package {package_name}: {e}",
                            exc_info=True,
                        )
    except ImportError:
        logger.warning("'tools' package not found or error during import.")
    except Exception:
        logger.exception("Unexpected error during load_tools execution.")


async def initialize_clients():
    """Initialize all registered clients using the client registry."""
    try:
        from framework.client_registry import initialize_all_clients

        logger.info("Initializing registered clients...")
        success = await initialize_all_clients()
        if success:
            logger.info("All clients initialized successfully")
        else:
            logger.warning("Some clients failed to initialize")
        return success
    except ImportError:
        logger.warning("Client registry not found, skipping client initialization")
        return True
    except Exception as e:
        logger.exception(f"Unexpected error during client initialization: {e}")
        return False


# --- Function to process deferred registrations ---
def process_deferred_registrations():
    """
    Processes agents and tools stored in deferred_registrations using a
    multi-phase approach:
    1. Instantiate Sub-Agents defined via @register_agent.
    2. Register Standard Tools defined via @tool.
    3. Register instantiated Sub-Agents AS Tools onto their target master agent.
    Performs uniqueness checks at appropriate stages.
    """
    logger.info(f"Processing {len(deferred_registrations)} deferred registrations (bootstrap)...")

    # Lists to hold intermediate data
    sub_agents_to_register_as_tools = []
    processed_indices = set() # Track indices processed in any phase

    # --- Phase 1: Instantiate Sub-Agents ---
    logger.info("--- Phase 1: Processing deferred SUB-AGENT INSTANTIATION ---")
    for index, reg_info in enumerate(deferred_registrations):
        if reg_info.get("registration_type") != "sub_agent":
            continue

        agent_config = reg_info.get("agent_config", {})
        AgentClass = reg_info.get("sub_agent_class")
        sub_agent_name = agent_config.get("name")
        target_master_name = reg_info.get("target_master_agent_name")

        if not AgentClass or not sub_agent_name:
            logger.error(f"Skipping invalid sub-agent registration: Missing class or name. Config: {agent_config}")
            processed_indices.add(index)
            continue

        # *** Agent Uniqueness Check ***
        if sub_agent_name in agent_registry:
            logger.error(f"Duplicate agent name found: '{sub_agent_name}'. Skipping instantiation for class {AgentClass.__name__}.")
            processed_indices.add(index)
            continue

        logger.debug(f"Attempting to instantiate sub-agent '{sub_agent_name}' from class {AgentClass.__name__}")
        try:
            # Dependencies from config.py (shared)
            if not llm_service:
                 raise ValueError("LLMService instance is not available for agent instantiation.")
            if not call_tracker: # Assuming shared call_tracker from config
                raise ValueError("CallTracker instance is not available for agent instantiation.")

            # Create new ToolManager for this sub-agent
            sub_agent_tool_manager = ToolManager(agent_name=sub_agent_name)

            # Instantiate the sub-agent class
            sub_agent_instance = AgentClass(
                 name=sub_agent_name,
                 # --- Dependency Injection ---
                 llm_service=llm_service, # Use shared service
                 tool_manager=sub_agent_tool_manager, # Per-agent instance
                 call_tracker=call_tracker, # Use shared tracker
                 # --- Pass through config from @agent decorator ---
                 system_prompt=agent_config.get("system_prompt"), # Pass decorator value (can be None)
                 llm_config=agent_config.get("llm_config"),
                 examples=agent_config.get("examples"),
                 icon=agent_config.get("icon"),
                 enable_reasoning=agent_config.get("enable_reasoning", False),
                 reasoning_llm_config=agent_config.get("reasoning_llm_config"),
                 reasoning_prompt_template=agent_config.get("reasoning_prompt_template"),
                 reasoning_max_thought_steps=agent_config.get("reasoning_max_thought_steps", 3),
                 custom_instructions=agent_config.get("custom_instructions"),
                 additional_context_for_prompt=agent_config.get("additional_context_for_prompt"),
                 enable_self_reflection=agent_config.get("enable_self_reflection", False),
                 reflection_llm_config=agent_config.get("reflection_llm_config"),
                 reflection_prompt_template=agent_config.get("reflection_prompt_template"),
                 # Pass description through kwargs for BaseAgent.__init__
                 description=agent_config.get("description")
            )

            agent_registry[sub_agent_name] = sub_agent_instance
            logger.info(f"Successfully instantiated and registered sub-agent: '{sub_agent_name}'")

            # Add details needed for Phase 3 (registering as tool)
            sub_agents_to_register_as_tools.append({
                 "sub_agent_instance": sub_agent_instance,
                 "target_master_agent_name": target_master_name,
                 "agent_config": agent_config, # Pass config for tool details
            })

        except Exception as e:
            logger.error(f"Failed to instantiate or register sub-agent '{sub_agent_name}': {e}", exc_info=True)
            # Still mark as processed to avoid retrying later phases
        finally:
             processed_indices.add(index) # Mark as processed regardless of success/failure

    # --- Remove Phase 1 processed items from original list ---
    # Iterate backwards to safely remove items by index
    indices_to_remove_phase1 = {idx for idx, reg in enumerate(deferred_registrations) if reg.get("registration_type") == "sub_agent"}
    for index in sorted(indices_to_remove_phase1, reverse=True):
         try:
             del deferred_registrations[index]
         except IndexError:
              logger.warning(f"Index {index} out of range when cleaning phase 1 deferred_registrations.")

    # --- Phase 2: Register Standard Tools ---
    logger.info("--- Phase 2: Processing deferred STANDARD TOOL registrations ---")
    processed_indices_phase2 = set() # Track indices processed in this phase

    for index, reg_info in enumerate(deferred_registrations):
        # Check if it's explicitly a standard tool or assume if type is missing
        if reg_info.get("registration_type") != "standard_tool" and "registration_type" in reg_info:
             continue # Skip items not for this phase

        # Use the reg_info dictionary directly
        tool_config = reg_info.copy() # Work with a copy
        target_agent_name = tool_config.pop("target_agent_name", None)
        tool_name = tool_config.get("name")
        callable_func = tool_config.pop("func", None)
        tool_config.pop("registration_type", None) # Clean up marker

        if not tool_name or not callable_func:
            logger.error(f"Skipping invalid standard tool registration: Missing name or func. Config: {reg_info}")
            processed_indices_phase2.add(index)
            continue

        target_agent = agent_registry.get(target_agent_name)
        if not target_agent:
            logger.warning(f"Target agent '{target_agent_name}' not found for standard tool '{tool_name}'. Skipping registration.")
            processed_indices_phase2.add(index)
            continue

        # Instantiate the BaseTool
        try:
            tool_instance = BaseTool(func=callable_func, **tool_config)
        except Exception as e:
            logger.error(f"Failed to instantiate BaseTool for standard tool '{tool_name}': {e}", exc_info=True)
            processed_indices_phase2.add(index)
            continue # Skip registration

        # Attempt registration
        try:
            target_agent.register_tool(tool_instance)
            # Logging moved inside register_tool/ToolManager
        except ValueError as ve: # Catch duplicate name error
            logger.error(f"Failed to register standard tool '{tool_name}' on agent '{target_agent.name}': {ve}")
        except Exception as e:
            logger.error(f"Unexpected error registering standard tool '{tool_name}' on agent '{target_agent.name}': {e}", exc_info=True)
        finally:
             processed_indices_phase2.add(index) # Mark as processed

    # --- Remove Phase 2 processed items from original list ---
    indices_to_remove_phase2 = {idx for idx, reg in enumerate(deferred_registrations) if reg.get("registration_type") == "standard_tool" or ("registration_type" not in reg and "target_agent_name" in reg)} # Logic to identify standard tools
    for index in sorted(indices_to_remove_phase2, reverse=True):
         try:
             del deferred_registrations[index]
         except IndexError:
              logger.warning(f"Index {index} out of range when cleaning phase 2 deferred_registrations.")


    # --- Phase 3: Register Sub-Agents as Tools ---
    logger.info("--- Phase 3: Processing SUB-AGENT AS TOOL registrations ---")
    for sub_agent_reg_info in sub_agents_to_register_as_tools:
        sub_agent_instance = sub_agent_reg_info["sub_agent_instance"]
        target_master_name = sub_agent_reg_info["target_master_agent_name"]
        agent_config = sub_agent_reg_info["agent_config"]
        sub_agent_name = agent_config.get("name") # Name of the sub-agent itself

        target_master_agent = agent_registry.get(target_master_name)
        if not target_master_agent:
            logger.error(f"Cannot register sub-agent '{sub_agent_name}' as tool: Target master agent '{target_master_name}' not found in registry.")
            continue

        # --- Define Schema for the Wrapper Tool ---
        # Dynamically create a Pydantic model for the wrapper's expected inputs
        sub_agent_wrapper_model_name = f"{sub_agent_name}InputModel"
        try:
            SubAgentWrapperInputModel = create_model(
                sub_agent_wrapper_model_name,
                task_description=(str, Field(..., description="The detailed task or question to delegate to the sub-agent.")),
                relevant_context=(Optional[str], Field(default=None, description="Optional context relevant to the task for the sub-agent.")),
                # Exclude 'stream' and '**kwargs' as they are framework-level, not LLM inputs
            )
            logger.debug(f"Created dynamic input model '{sub_agent_wrapper_model_name}' for sub-agent wrapper.")
        except Exception as model_creation_error:
             logger.error(f"Failed to create input model for sub-agent wrapper '{sub_agent_name}': {model_creation_error}", exc_info=True)
             SubAgentWrapperInputModel = None # Fallback if model creation fails


        # Create the wrapper function dynamically
        async def sub_agent_tool_wrapper(
            task_description: str,
            relevant_context: str | None = None,
            stream: bool = True,
            **kwargs # To receive framework context like conversation_id, execution_id
            ) -> Any:
            """Dynamically generated wrapper to call a sub-agent's run method."""
            # Use sub_agent_instance captured from the outer scope
            local_sub_agent_instance = sub_agent_instance
            master_agent_name_for_log = target_master_agent.name # Use name from found instance

            logger.info(f"Master agent '{master_agent_name_for_log}' invoking sub-agent tool '{local_sub_agent_instance.name}' via wrapper with stream={stream}.")

            conversation_id = kwargs.get("conversation_id")
            parent_call_id = kwargs.get("execution_id") # ID of this wrapper execution

            if not conversation_id:
                 logger.warning(f"Sub-agent wrapper for '{local_sub_agent_instance.name}' called without 'conversation_id'.")

            # Call the sub-agent's run method
            return await local_sub_agent_instance.run(
                 message=task_description,
                 history=[], # Pass empty history by default for now
                 stream=stream,
                 parent_call_id=parent_call_id,
                 conversation_id=conversation_id,
                 message_id=None # Not currently available here directly
            )

        # Instantiate BaseTool for the wrapper
        sub_agent_tool_description = (
            agent_config.get("description")
            or f"Delegates tasks to the {sub_agent_name} agent."
        )
        try:
            sub_agent_tool_instance = BaseTool(
                 func=sub_agent_tool_wrapper, # Use the wrapper
                 name=sub_agent_name, # Use sub-agent's name as tool name
                 description=sub_agent_tool_description,
                 icon=agent_config.get("icon"),
                 group="SubAgents", # Assign to a group
                 callable_type="sub_agent", # Mark as sub-agent type
                 args_schema=SubAgentWrapperInputModel,
            )
        except Exception as e:
             logger.error(f"Failed to instantiate BaseTool for sub-agent wrapper '{sub_agent_name}': {e}", exc_info=True)
             continue # Skip registration

        # Attempt registration on the target master agent
        try:
            target_master_agent.register_tool(sub_agent_tool_instance)
            # Logging moved inside register_tool/ToolManager
        except ValueError as ve: # Catch duplicate name error
            logger.error(f"Failed to register sub-agent '{sub_agent_name}' as tool on master '{target_master_agent.name}': {ve}")
        except Exception as e:
            logger.error(f"Unexpected error registering sub-agent '{sub_agent_name}' as tool on master '{target_master_agent.name}': {e}", exc_info=True)


    # --- Final Cleanup & Logging ---
    if deferred_registrations:
         logger.warning(f"{len(deferred_registrations)} items remained unprocessed in deferred_registrations. This should not happen.")
         logger.debug(f"Unprocessed deferred items: {deferred_registrations}")
    deferred_registrations.clear() # Clear anything remaining (should be empty)
    logger.info("Deferred registration processing complete.")


async def bootstrap_app_async():
    """Async version of bootstrap process."""
    logger.info("Loading agent modules (bootstrap_app_async)...")
    load_agents() # Loads sub-agents
    
    if not master_agent:
        logger.critical("MasterAgent (from core.config) not available. Halting tool/sub-agent processing.")
        return []

    logger.info("Loading tool modules (bootstrap_app_async)...")
    load_tools() 
    
    logger.info("Processing deferred registrations (bootstrap_app_async)...")
    process_deferred_registrations() 
    
    await initialize_clients()
    logger.info(f"Bootstrap async complete. Registry has {len(agent_registry.values())} agents.")
    return list(agent_registry.values())


def bootstrap_app():
    """Synchronous bootstrap function that runs the async bootstrap."""
    logger.info("--- Starting Application Bootstrap (via bootstrap.py module end) --- ")
    global _bootstrap_task
    try:
        loop = asyncio.get_event_loop() # Changed from get_running_loop to handle no loop case
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
    
    if loop.is_closed(): # If got a closed loop, make a new one
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

    _bootstrap_task = loop.create_task(bootstrap_app_async())
    agents = loop.run_until_complete(_bootstrap_task)
    logger.info("--- Application Bootstrap Complete (via bootstrap.py module end) --- ")
    return agents


# Create a reference to the bootstrap task
_bootstrap_task = None


async def get_registered_agents():
    """Get the list of registered agents, waiting for bootstrap if needed."""
    global _bootstrap_task
    if _bootstrap_task is None:
        # Bootstrap hasn't run yet? This shouldn't happen if bootstrap_app() is called
        logger.warning("get_registered_agents called before bootstrap task was created.")
        return list(agent_registry.values()) # Return whatever might be there

    if not _bootstrap_task.done():
        logger.info("Waiting for bootstrap task to complete...")
        await _bootstrap_task # Wait for bootstrap_app_async to finish
    return list(agent_registry.values())


# Initial call to start the bootstrap process when bootstrap.py is imported
bootstrap_app()
