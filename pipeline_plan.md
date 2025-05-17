Project Plan: Agent Framework Refactor to Pipeline Architecture
1. Overview of Application and Codebase
Application Purpose: The project is a Python-based framework for building and running autonomous agents. These agents can interact with users, use tools (including calling other sub-agents), and manage conversation history. The framework is designed to be modular, allowing developers to define custom agents and tools.
Core Functionality:
Agent Definition: Agents are Python classes, typically inheriting from BaseAgent.
Tool Management: Agents can have tools registered to them. Tools are Python functions, often wrapped by BaseTool.
LLM Interaction: Agents use an LLM service (e.g., OpenAI) for generating responses and deciding on tool usage.
Conversation Handling: Manages message history and the flow of interaction between user, agent, and tools.
Streaming: Supports streaming responses for real-time interaction.
Decorators: A key feature is the use of decorators (@agent, @tool, @planner, @register_agent) to configure and register components, and to add extended behaviors like planning.
Bootstrapping: A bootstrap process loads and registers all agents and tools dynamically.
Key Goal of this Refactor: To move complex conditional logic (especially for the @planner functionality) out of the BaseAgent.run() method and into a more composable "pipeline" of execution stages. This will make BaseAgent simpler and make it easier to add new decorators for features like self-reflection or advanced error handling.
2. Current Directory Structure & Key File Interdependencies
The primary files involved in this refactor are within the agent-server directory:
agent-server/
main.py:
Purpose: FastAPI application entry point. Sets up the server, endpoints for agent interaction, listing agents/tools, and handles basic server lifecycle.
Dependencies: core.bootstrap (to ensure agents are loaded), core.config (for settings, master_agent instance), framework.enhanced_logger, framework.models, prompts.
Interactions: Receives requests, forwards them to the master_agent (or other agents if extended) via its .run() method.
core/
config.py:
Purpose: Manages application settings (via Pydantic BaseSettings), LLM configurations, default prompts, and initializes core singleton instances like llm_service, call_tracker, and the master_agent.
Dependencies: framework.llm_service, framework.call_tracker, framework.tool_manager, agents.master_agent (for instantiation).
Interactions: Provides configuration and core service instances to the rest of the application, especially bootstrap.py and main.py.
bootstrap.py:
Purpose: Dynamically loads agent and tool modules, processes deferred registrations (from decorators), and initializes clients. Ensures all components are ready.
Dependencies: framework.registry, framework.BaseAgent, framework.ToolManager, framework.BaseTool, core.config (for master_agent, llm_service, call_tracker).
Interactions: Populates agent_registry and configures agents with their tools. Crucial for making agents and tools discoverable and usable.
framework/
base_agent.py:
Purpose: Foundational class for all agents. Manages LLM interaction (delegated to Conversation), tool calling (call_tool), and the main agent execution logic (run method). This is the primary file to be refactored.
Dependencies: framework.llm_service, framework.tool_manager, framework.call_tracker, framework.conversation.conversation_manager, framework.models, prompts, error_handling.
Interactions: Its run() method is the entry point for agent execution. call_tool() is used by ConversationManager to execute tools. Contains the current complex logic for the @planner decorator.
base_tool.py:
Purpose: Represents a callable tool, storing its metadata, function, and configuration.
Dependencies: framework.models (for ToolExample, RetryStrategy).
Interactions: Instantiated by bootstrap.py (via deferred_registrations from @tool decorator) and registered with an agent's ToolManager. Called by BaseAgent.call_tool().
conversation/conversation_manager.py:
Purpose: Manages the turn-by-turn flow of a single agent interaction: LLM calls, tool execution requests, history updates, and streaming.
Dependencies: framework.enhanced_logger, framework.models, framework.llm_service, framework.tool_manager, framework.openai_utils.
Interactions: Called by BaseAgent (specifically, the _core_conversation_stage after refactor) to handle a conversational turn. Uses tool_executor (which is BaseAgent.call_tool) to run tools.
decorators.py:
Purpose: Defines decorators like @agent, @tool, @planner, @register_agent. These decorators configure classes/functions and add them to deferred_registrations for bootstrap.py to process.
Dependencies: core.config (for default prompt/LLM configs), framework.models, framework.tool_manager.
Interactions: Modifies agent classes or tool functions, storing metadata and queuing them for registration. The @planner decorator currently influences BaseAgent's structure significantly.
tool_manager.py: Manages tools for a specific agent.
llm_service.py: Interface/implementation for LLM communication.
call_tracker.py: Tracks agent and tool calls.
registry.py: Holds agent_registry and deferred_registrations.
models.py: Pydantic models for requests, responses, history, etc.
enhanced_logger.py: Custom logging setup.
prompts.py:
Purpose: Utility functions for generating system prompts for agents, formatting context, examples, and tool information.
Dependencies: core.config (for DEFAULT_BASE_SYSTEM_PROMPT).
Interactions: Used by BaseAgent (and potentially decorators or bootstrap.py) to create system prompts.
agents/: Contains agent implementations (e.g., master_agent.py).
tools/: Contains tool implementations.
Diagrammatic Flow (Simplified Current State for Planner):
main.py (endpoint) -> MasterAgent.run()
-> BaseAgent.run()
-> IF @planner is configured:
-> _run_with_planner()
-> Planner LLM call (produces plan)
-> IF plan exists:
-> Setup ConversationManager with augmented system prompt (including plan).
-> ConversationManager.run()
-> Solver LLM calls & Tool executions (via BaseAgent.call_tool)
-> ELSE (no plan needed):
-> Setup ConversationManager with standard system prompt.
-> ConversationManager.run()
-> Standard LLM calls & Tool executions
-> ELSE (no planner):
-> Setup ConversationManager with standard system prompt.
-> ConversationManager.run()
-> Standard LLM calls & Tool executions
3. Hard Requirements for the Refactor
Preserve Decorator Functionality: Developers MUST be able to continue using @agent, @tool, @planner, and @register_agent (and future decorators like @self_reflect, @error_handler) as simple one-liners to configure components and add enhanced behaviors. No additional manual steps should be required by the developer using the decorator.
Simplicity and Readability: The refactored code, especially in BaseAgent.py, MUST be significantly simpler, more readable, and easier to understand than the current implementation with deeply nested conditional logic.
High-Quality Code: The solution must adhere to Python best practices, be well-structured, and maintainable. This includes clear separation of concerns.
Extensibility: The new architecture must make it straightforward to add new decorators and their corresponding behaviors (pipeline stages) without major modifications to BaseAgent.run() itself.
No Degradation of Existing Features: All current functionalities (streaming, tool calling, history management, call tracking, logging, basic agent execution, planner functionality) MUST continue to work as expected.
Python-Native Solution: The core refactoring should leverage Python's features (async, functions, classes, decorators) rather than relying on external workflow engines for the pipeline itself.
Self-Contained Pipeline Logic: The pipeline execution logic should be encapsulated within the framework, ideally managed by BaseAgent.
Developer Ease of Use: Creating new agents, tools, or adding behaviors via decorators should remain intuitive and require minimal boilerplate.
4. Detailed Project Plan & Steps for Refactoring
This plan implements the "Agent Execution Pipeline" concept discussed previously.
Phase 1: Core Pipeline Infrastructure Setup
Step 1.1: Create AgentExecutionContext
File: agent-server/framework/execution_context.py (new file).
Action: Define the AgentExecutionContext class.
Attributes:
message: str
history: list (OpenAI message format, without initial system prompt)
stream: bool
conversation_id: str | None
message_id: str | None (the ID for the current user message/agent interaction)
agent_run_call_id: str (the call tracker ID for the entire agent run)
parent_call_id: str | None (call tracker ID of the parent, if any)
agent: "BaseAgent" (the instance of the agent being run)
system_prompt: str (initialized from agent.system_prompt)
llm_config: Dict[str, Any] (initialized from agent.llm_config)
_chunk_queue: asyncio.Queue | None (initialized if stream is true)
final_response: AgentResponse | None (for non-streaming result)
custom_data: Dict[str, Any] (a general-purpose dict for stages to pass data)
Methods:
__init__(...): To initialize all attributes.
async yield_chunk_if_streaming(self, chunk: Dict[str, Any]): Puts chunk on _chunk_queue.
async end_stream_if_streaming(self): Puts None (sentinel) on _chunk_queue.
Rationale: Centralizes all data and services needed by pipeline stages.
Step 1.2: Define NextStageCallable Type Alias
File: agent-server/framework/execution_context.py (or a new framework/types.py).
Action: from typing import Callable, Awaitable; NextStageCallable = Callable[[AgentExecutionContext], Awaitable[None]]
Rationale: Provides clear type hinting for pipeline stages.
Step 1.3: Modify BaseAgent for Pipeline Stages
File: agent-server/framework/base_agent.py
Action:
Add class attribute: _pipeline_stages_config: list[Dict[str, Any]] = [] (This will store dicts with stage func and optional config from decorators).
Modify __init__:
self._pipeline_stages_instances: list[NextStageCallable] = []
Iterate through self.__class__._pipeline_stages_config. For each entry, if it's a simple function, add it. If it's a config dict that points to a stage factory, call the factory with self to get the stage instance. This allows stages to be configured at decorator time but still have access to self if needed (though direct access should be minimized in favor of context.agent).
A simpler initial approach: _pipeline_stages: list[NextStageCallable] = [] (class attribute) populated directly by decorators. Then self._final_pipeline = list(self.__class__._pipeline_stages) + [self._core_conversation_stage].
Add self._final_pipeline.append(self._core_conversation_stage) to the __init__ after populating from class stages.
Rationale: Prepares BaseAgent to hold and build its execution pipeline.
Step 1.4: Refactor BaseAgent.run() to be a Pipeline Runner
File: agent-server/framework/base_agent.py
Action:
Completely rewrite the run method.
Initialization:
Generate current_message_id and agent_run_call_id (as currently done).
Perform convert_to_openai_messages on input history to prepare processed_history.
Instantiate AgentExecutionContext with message, processed_history, stream, conversation_id, current_message_id, agent_run_call_id, parent_call_id, and self (as agent_instance).
Pipeline Construction (Chaining):
Define an async def final_pipeline_action(ctx: AgentExecutionContext):
    # This action is called after the last stage in the pipeline completes.
    # Its primary role is to ensure the stream is properly closed if streaming.
    await ctx.end_stream_if_streaming()

chained_call = final_pipeline_action # Start with the final action

# Loop through the pipeline stages in reverse order to build the chain
# Each stage, when called, will execute its logic and then call the 'next_in_chain_func'
# which is the stage that was processed before it in this reversed loop (or final_pipeline_action).
for stage_func in reversed(self._final_pipeline):
    # Use a closure to capture the current stage_func and the current state of chained_call
    # which will be the 'next_in_chain_func' for this current_stage_func.
    def create_stage_invoker(current_stage_function_to_execute, next_function_in_chain):
        async def invoker_function(context_argument: AgentExecutionContext):
            # Execute the current stage, passing it the context and the next function in the chain
            await current_stage_function_to_execute(context_argument, next_function_in_chain)
        return invoker_function
    
    chained_call = create_stage_invoker(stage_func, chained_call)

# At this point, chained_call is the entry point to the entire pipeline.
# Calling chained_call(context) will execute the first stage, which calls the second, and so on.

Execution & Response Handling:
pipeline_execution_task = asyncio.create_task(chained_call(context))
If stream:
Define an async def stream_generator():
try...finally block to ensure call_tracker.end_call.
Loop: chunk = await context._chunk_queue.get(), if None break, yield chunk, context._chunk_queue.task_done().
await pipeline_execution_task (to ensure completion/raise exceptions).
self.call_tracker.end_call(...) for success.
Catch exceptions, self.call_tracker.end_call(...) for error, potentially cancel pipeline_execution_task, yield an error chunk.
Return stream_generator().
Else (not stream):
try...finally block for call_tracker.end_call.
await pipeline_execution_task.
final_agent_response = context.final_response.
Validate final_agent_response is AgentResponse; create default error if not.
self.call_tracker.end_call(...) for success.
Return final_agent_response.
Catch exceptions, self.call_tracker.end_call(...) for error, return error AgentResponse.
Rationale: This makes run() generic, delegating all specific logic to stages.
Step 1.5: Create BaseAgent._core_conversation_stage()
File: agent-server/framework/base_agent.py
Action:
Define async def _core_conversation_stage(self, context: AgentExecutionContext, next_call: NextStageCallable): (Note: next_call won't be used by this stage as it's typically terminal for response generation).
Logic:
Instantiate ConversationManager:
Pass agent_name=context.agent.name, agent_id=context.agent_run_call_id.
Pass llm_service=context.agent.llm_service, tool_manager=context.agent.tool_manager.
Crucially, pass system_prompt=context.system_prompt and llm_config=context.llm_config (these may have been modified by previous stages).
Pass tool_executor=context.agent.call_tool.
Call response_or_generator = await convo_manager.run(...):
Pass message=context.message, history=context.history (already prepped).
Pass conversation_id=context.conversation_id, message_id=context.message_id, stream=context.stream.
If context.stream:
Assert response_or_generator is an AsyncGenerator.
async for chunk in response_or_generator: await context.yield_chunk_if_streaming(chunk).
Else (not context.stream):
Assert response_or_generator is an AgentResponse.
context.final_response = response_or_generator.
This method does not call await next_call(context) because it's the primary response-generating stage for the turn. The final_pipeline_action defined in run() will handle any final cleanup like closing the stream.
Rationale: Isolates the core conversation logic into a standard pipeline stage.
Phase 2: Refactor @planner Decorator and Planner Logic
Step 2.1: Modify @planner Decorator
File: agent-server/framework/decorators.py
Action:
The @planner decorator will no longer assume direct modification of BaseAgent.
It will store its specific configurations (e.g., planner_system_prompt_template, planner_user_prompt_template, planner_llm_config) on the decorated class, perhaps in cls._planner_decorator_config = {...}.
Define the async def planner_stage(context: AgentExecutionContext, next_call: NextStageCallable): function inside the decorator (or as a helper function it calls). This stage function will have access to context.agent and thus can retrieve _planner_decorator_config.
Append planner_stage to cls._pipeline_stages (or cls._pipeline_stages_config if using the more advanced registration). Ensure it's added before where the core conversation stage would conceptually be. The pipeline runs in the order stages are added to _final_pipeline.
Rationale: Decouples planner logic from BaseAgent structure, making it a composable stage.
Step 2.2: Implement planner_stage Function (within/called by @planner decorator)
File: agent-server/framework/decorators.py
Action:
The planner_stage function will encapsulate all logic currently in BaseAgent._run_with_planner()'s "Planning Phase."
Access agent and config: agent = context.agent, p_config = agent._planner_decorator_config.
Call Tracker: Start/end planner_phase call tracking using agent.call_tracker.
Yield Chunks: Use await context.yield_chunk_if_streaming(...) for PLANNER_START, PLANNER_END, PLANNER_ERROR chunks. These chunks must include conversation_id and message_id from the context.
Prepare Planner Input:
Get tools_for_planner_openai from agent.tool_manager.
Format tools_str and tool_names_str using prompts.py functions.
Format planner_system_prompt and planner_user_content using templates from p_config and context.message, context.history.
Call Planner LLM: Use agent.llm_service with p_config.planner_llm_config.
Parse Output: Parse the JSON response from the planner.
Conditional Logic & Context Modification:
If plan is needed (based on parsed_planner_output):
Construct planner_text_output_for_solver.
Modify context.system_prompt: context.system_prompt = agent.system_prompt + plan_guidance_intro + planner_text_output_for_solver + "---" (Note: agent.system_prompt is the original system prompt for this agent, ensuring the plan is added to the correct base).
Optionally, context.llm_config could be modified if the planner suggests different parameters for the solver phase.
If no plan is needed, context.system_prompt and context.llm_config remain as they were (typically the agent's defaults).
Call Next Stage: await next_call(context).
Rationale: Encapsulates all planner-specific logic into its dedicated pipeline stage.
Step 3: Review all the prior work and ensure there are no gaps or logic errors
Ensure main.py endpoints function as expected.
Check bootstrap.py logs for correct loading and registration.
Review call_tracker output for accurate representation of calls (agent_run, planner_phase, tool_calls, etc.).
Phase 4: Cleanup and Final Review
Step 4.1: Remove Obsolete Code from BaseAgent
Delete the _run_with_planner method.
Remove the old if hasattr(self, '_planner_config'): block and its associated logic from the original run() method.
File: agent-server/framework/base_agent.py.
Step 4.2: Simplify BaseAgent.run()
Ensure BaseAgent.run() now only contains the generic pipeline execution logic and no feature-specific (like planner) conditional paths.
File: agent-server/framework/base_agent.py.
Step 4.3: Code Review
Review all modified files for clarity, correctness, adherence to requirements, and Python best practices.
Pay special attention to BaseAgent.py, decorators.py (the @planner decorator), and the new execution_context.py.
Ensure all type hints are correct and comprehensive.
Step 4.4: Update Documentation (Internal)
Briefly document the new pipeline architecture, AgentExecutionContext, and how decorators contribute stages. This will be vital for onboarding new developers or for future maintainers.
Additional Considerations for the Implementing Agent:
Error Handling within Stages: Each stage is responsible for its own internal error handling. If a stage encounters a critical error it cannot recover from, it should generally re-raise it to be caught by the main try/except in BaseAgent.run(). It can also yield specific error chunks via context.yield_chunk_if_streaming() before raising.
State Management: Stages primarily interact by modifying the AgentExecutionContext. Avoid stages relying on direct side effects on the agent instance if possible, to keep them more isolated.
Order of Decorators/Stages: The order in which decorators are applied to an agent class will determine the order of stages in cls._pipeline_stages. This order will be preserved in self._final_pipeline. For example, @planner should typically result in its stage running before the _core_conversation_stage. Future decorators like @self_reflect would add stages after it.
Idempotency (where applicable): While not strictly required for all stages, consider if stages that modify context (like context.system_prompt) could be run multiple times without adverse effects if a more complex retry/reflection loop were introduced later.
Imports: Be careful with imports in the new execution_context.py and within stage functions defined in decorators.py to avoid circular dependencies. Use TYPE_CHECKING blocks for type hints if necessary.