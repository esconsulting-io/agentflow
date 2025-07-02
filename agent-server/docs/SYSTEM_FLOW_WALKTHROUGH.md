# Agent System Flow Walkthrough

This document provides a detailed walkthrough of how the agent system works, from startup to request processing, with code citations for every step.

## 1. System Startup and Agent Initialization

### 1.1 Application Startup
The system starts in `agent-server/app/main.py`:

```python
# main.py:213-224
@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application startup and shutdown events."""
    # Startup
    logger.info("Starting application initialization...")
    
    # Initialize core services and agents
    from core.startup import initialize_app
    services = await initialize_app()
    
    # Initialize knowledge bases if configured
    if GLOBAL_KNOWLEDGE_BASES:
        # Convert dictionaries to KnowledgeConfig objects
        kb_configs = [KnowledgeConfig(**kb_config) for kb_config in GLOBAL_KNOWLEDGE_BASES]
        await KnowledgeBaseRegistry.initialize(kb_configs)
```

### 1.2 Framework Initialization
The `initialize_app()` function handles the initialization in `agent-server/core/startup.py`:

```python
# startup.py:164-188
async def initialize_app() -> Dict[str, Any]:
    """Initialize the application."""
    logger.info("Application startup: Initializing core services and components...")
    
    services = await create_services()
    
    # Update config module with instances
    import core.config
    core.config.llm_service = services["llm_service"]
    core.config.call_tracker = services["call_tracker"]
    core.config.master_agent = services["master_agent"]
    
    logger.debug("Loading 'agents', 'tools', and 'framework.tools.internal' packages to trigger decorators...")
    load_modules("agents")
    load_modules("tools")
    load_modules("framework.tools.internal")
    
    # Process deferred registrations
    process_deferred_registrations(services)
```

### 1.3 Service Creation
The core services are created in `startup.py:23-49`:

```python
# startup.py:23-49
async def create_services() -> Dict[str, Any]:
    """Create and register core services."""
    if not settings or not settings.OPENAI_API_KEY:
        logger.error("OpenAI API key not configured. Application cannot start LLM services.")
        raise ValueError("OpenAI API key not configured. Please set OPENAI_API_KEY environment variable.")
    
    logger.debug("Creating core services: LLMService, CallTracker.")
    openai_client = AsyncOpenAI(api_key=settings.OPENAI_API_KEY)
    llm_service = OpenAICompletionService(client=openai_client)
    call_tracker = CallTracker(max_history=settings.CALL_TRACKER_MAX_HISTORY)
    
    ServiceRegistry.register('llm_service', llm_service)
    ServiceRegistry.register('call_tracker', call_tracker)
    logger.debug("Core services registered in ServiceRegistry.")
    
    # Create master agent with minimal setup
    master_agent = MasterAgent(name=MASTER_AGENT_NAME)
    
    # Register master agent
    agent_registry[MASTER_AGENT_NAME] = master_agent
```

### 1.4 Deferred Registration Processing
The deferred registrations are processed in two passes:

```python
# startup.py:86-162 (process_deferred_registrations)
def process_deferred_registrations(services: Dict[str, Any]) -> None:
    """Process deferred registrations in two passes: agents, then tools."""
    from framework.tools.base_tool import BaseTool
    
    # --- PASS 1: AGENT REGISTRATION ---
    if not deferred_agent_registrations:
        logger.info("No deferred agent registrations to process.")
    else:
        logger.info(f"Processing {len(deferred_agent_registrations)} deferred agent registrations...")
        for reg_info in deferred_agent_registrations:
            sub_agent_class = reg_info.get("sub_agent_class")
            agent_config = reg_info.get("agent_config", {})
            agent_name = agent_config.get("name", "UnnamedSubAgent")
            master_agent_name = reg_info.get("target_master_agent_name")
            master_agent = agent_registry.get(master_agent_name)

            if not master_agent:
                logger.error(f"Master agent '{master_agent_name}' not found for sub-agent '{agent_name}'. Skipping.")
                continue

            if agent_name not in agent_registry:
                logger.info(f"Sub-agent '{agent_name}' not in registry, instantiating now.")
                instance = sub_agent_class(name=agent_name)
                agent_registry[agent_name] = instance
                
                # Register the sub-agent as a tool with the master agent
                logger.info(f"Registering sub-agent '{agent_name}' as a tool with master agent '{master_agent_name}'")
                master_agent.register_agent(instance)
```

## 1.5 Service Registry & Dependency Injection

The system uses a ServiceRegistry pattern for dependency management:

```python
# startup.py:23-49 (create_services)
async def create_services() -> Dict[str, Any]:
    """Create and register core services."""
    logger.debug("Creating core services: LLMService, CallTracker.")
    openai_client = AsyncOpenAI(api_key=settings.OPENAI_API_KEY)
    llm_service = OpenAICompletionService(client=openai_client)
    call_tracker = CallTracker(max_history=settings.CALL_TRACKER_MAX_HISTORY)
    
    ServiceRegistry.register('llm_service', llm_service)
    ServiceRegistry.register('call_tracker', call_tracker)
```

Services are accessed throughout the system via:
```python
# Example from base_agent.py
llm_service = ServiceRegistry.get('llm_service')
call_tracker = ServiceRegistry.get('call_tracker')
```

## 2. API Request Flow

### 2.1 Chat Endpoint
The frontend calls the `/chat` endpoint defined in `main.py:397-429`:

```python
# main.py:397-401
@app.post("/chat", response_model=None)
async def call_agent(
    agent_request: AgentRequest,
) -> Union[FastAPIStreamingResponse, List[Dict[str, Any]]]:
```

The frontend adds an `/api/` proxy to these requests, so the actual URL is `/api/chat`.

### 2.2 Streaming vs Non-Streaming
The endpoint supports both modes based on the `stream` parameter:

```python
# main.py:419-422
# Route to appropriate handler
if agent_request.stream:
    return await streaming_request(agent_request, agent, conversation_id, message_id)
else:
    return await request(agent_request, agent, conversation_id, message_id)
```

For streaming:
```python
# main.py:70-119 (streaming_request function)
async def streaming_request(
    agent_request: AgentRequest, 
    agent, 
    conversation_id: str, 
    message_id: str
):
    """Handle streaming agent requests with SSE."""
    # ... creates an async generator that yields chunks
    # Use the framework's SSE response helper
    return create_sse_response(chunk_generator())
```

For non-streaming:
```python
# main.py:122-189 (request function)
async def request(
    agent_request: AgentRequest, 
    agent, 
    conversation_id: str, 
    message_id: str
):
    """Handle non-streaming agent requests by returning all chunks at once."""
    # ... collects all chunks from agent's generator
    # Return chunks array - same format as streaming but all at once
    return all_chunks
```

## 3. Agent Processing

### 3.1 Agent Run Method
The MasterAgent's `run` method is called (inherited from BaseAgent):

```python
# base_agent.py:690-699
async def run(
    self,
    message: str,
    conversation_id: str,
    message_id: str,
    history: Optional[List[Dict]] = None,
    parent_call_id: Optional[str] = None,
    call_id: Optional[str] = None,
    **kwargs
) -> AsyncGenerator[MessageChunk, None]:
```

### 3.2 Message Chunk Streaming
**ALL backend processes use MessageChunks for streaming**, as defined in `stream_models.py:16-39`:

```python
# stream_models.py:16-39
class MessageChunk(BaseModel):
    """Unified streaming chunk for all agent communications."""
    # Identity fields
    conversation_id: str
    message_id: str
    sequence_id: int = 0
    
    # Execution context
    call_id: str
    parent_call_id: Optional[str] = None
    root_call_id: str
    call_name: str
    call_type: ExecutionType
    call_depth: int = 0
    
    # Chunk metadata
    stage: ChunkStage  # START, INPUT, PROGRESS, RESULT, END
    state: ChunkState  # PENDING, ACTIVE, COMPLETE  
    status: ChunkStatus = ChunkStatus.SUCCESS  # SUCCESS, WARNING, ERROR, PARTIAL
    
    # Content
    content: Optional[Any] = None
    display_config: Optional[Dict[str, Any]] = None
```

### 3.3 Call Tracking & Execution Context

The system uses extensive call tracking for debugging and monitoring:

```python
# decorators.py:1162-1184 (@track_call decorator)
@track_call("conversation_run", "Conversation completed", auto_generate_call_id=True)
async def run(self, message: str, ...):
    # call_tracker.start_call() is called automatically
    # Your method logic here
    # call_tracker.end_call() is called automatically on success/error
```

Execution context tracks the call hierarchy:
```python
# stream_models.py:64-78 (ExecutionContext)
class ExecutionContext(BaseModel):
    """Context for tracking execution hierarchy and identity."""
    conversation_id: str
    message_id: str
    call_type: ExecutionType
    call_name: str
    call_id: str = Field(default_factory=lambda: f"call_{uuid.uuid4().hex[:8]}")
    root_call_id: str
    parent_call_id: Optional[str] = None
    call_depth: int = 0
```

### 3.4 Capability Overrides

Requests can override agent capabilities dynamically:
```python
# main.py:80-90 (building kwargs for capability overrides)
kwargs = {}
if agent_request.enable_retrieval is not None:
    kwargs['enable_retrieval_override'] = agent_request.enable_retrieval
if agent_request.enable_planning is not None:
    kwargs['enable_planning_override'] = agent_request.enable_planning
if agent_request.enable_reasoning is not None:
    kwargs['enable_reasoning_override'] = agent_request.enable_reasoning
if agent_request.enable_reflection is not None:
    kwargs['enable_reflection_override'] = agent_request.enable_reflection
```

**Important**: The frontend now initializes capability settings as `false` by default (not `null`), ensuring explicit control:
```typescript
// stores/tools.ts:14-17
const enableRetrieval = ref<boolean>(false)
const enablePlanning = ref<boolean>(false)
const enableReasoning = ref<boolean>(false)
const enableReflection = ref<boolean>(false)
```

### 3.5 Tool Schema Generation

The `@tool` decorator automatically generates schemas from function signatures:

```python
# decorators.py:436-496 (_generate_enhanced_pydantic_model_from_signature)
def _generate_enhanced_pydantic_model_from_signature(
    func: Callable[..., Any], func_name: str, param_descriptions: dict[str, str]
) -> type[BaseModel]:
    """
    Enhanced version that creates Pydantic model with rich OpenAI schema information.
    Uses the enhanced schema generation for better LLM guidance.
    """
    # Generate the enhanced OpenAI schema first
    enhanced_schema = create_enhanced_openai_schema(func, func_name, param_descriptions)
```

Parameter descriptions are extracted from docstrings:
```python
# decorators.py:190-223 (extract_param_descriptions)
def extract_param_descriptions(docstring: str) -> dict[str, str]:
    """
    Extract parameter descriptions from a docstring.
    
    Supports several docstring formats including Google style, NumPy style, and reST.
    """
```

## 4. Tool Calling Process

### 4.1 LLM Tool Selection
The agent uses the LLM service to decide on tool calls in BaseAgent's run method:

```python
# base_agent.py:960-965 (main conversation loop)
# 2. MAIN CONVERSATION LOOP
llm_turn = 1
max_turns = kwargs.get('max_turns', DEFAULT_MAX_TURNS)

while llm_turn <= max_turns:
    logger.info(f"LLM Turn {llm_turn}/{max_turns} for agent '{self.name}'")
```

The agent processes each LLM turn:
```python
# base_agent.py:968-982
# Process LLM turn with streaming
llm_result = None
async for chunk in self._process_llm_turn(
    messages=conversation_history,
    context=context,
    llm_turn=llm_turn,
    model_override=model_override,
    temperature_override=temperature_override
):
    # Check if this is the final result
    if isinstance(chunk, dict) and chunk.get("_is_final_result"):
        llm_result = chunk
    else:
        # It's a streaming chunk, yield it
        yield chunk
```

### 4.2 Tool Registration
Tools AND sub-agents are both registered as "tools" for the LLM:

```python
# base_agent.py:343-374 (register_agent)
def register_agent(self, agent_instance: 'BaseAgent'):
    """
    Register another agent as a tool that can be called by this agent.
    Creates a wrapper tool that converts the sub-agent to tool interface.
    """
    # ... validation code ...
    
    # Create wrapper tool using the factory
    wrapper_tool = agent_instance._sub_agent_tool_wrapper_factory(agent_instance)
    
    # Register the wrapper tool
    self.register_tool(wrapper_tool)
```

## 5. Tool and Sub-Agent Execution

### 5.1 Tool Executor
When the LLM decides to call a tool, the ToolExecutor handles it:

```python
# tool_executor.py:137-154
async def execute_tool(
    self,
    tool_name: str,
    llm_tool_call_id: str,
    args_str: str,
    conversation_id: str,
    message_id: str,
    agent_call_id: str,
    agent_root_call_id: str,
    invoking_agent_name: str,
) -> ToolResponse:
```

### 5.2 Sub-Agent Detection and Handling
The executor detects sub-agents and handles them differently:

```python
# tool_executor.py:217-235
# Execute the tool - direct for sub-agents, proper interface for regular tools
if tool_instance.callable_type == ExecutionType.SUB_AGENT:
    # Sub-agents: Call wrapper function directly with framework parameters
    self.logger.info(f"Executing sub-agent '{tool_name}' via wrapper function")
    
    # Add framework parameters that the sub-agent wrapper expects
    sub_agent_args = validated_args.copy()
    sub_agent_args.update({
        "parent_call_id": execution_context.call_id,
        "message_id": execution_context.message_id,
        "conversation_id": execution_context.conversation_id,
    })
    
    # Call the sub-agent wrapper function and get AsyncGenerator
    result = tool_instance.func(**sub_agent_args)
```

### 5.3 Sub-Agent Wrapper
The sub-agent wrapper is created by decorators and handles the interface:

```python
# decorators.py:1069-1111 (_create_sub_agent_wrapper_factory)
async def sub_agent_tool_wrapper(
    message: str,
    conversation_history: Optional[List[Dict[str, Any]]] = None,
    **kwargs
) -> AsyncGenerator[MessageChunk, None]:
    """Wrapper that adapts sub-agent interface to tool interface."""
    # ... parameter handling ...
    
    # Yield INPUT chunk first
    input_chunk = MessageChunk.from_context(
        context=execution_context,
        stage=ChunkStage.INPUT,
        state=ChunkState.ACTIVE,
        content=ToolRequest(
            name=sub_agent_instance.name,
            arguments={"message": message, "conversation_history": conversation_history}
        ).model_dump(),
        display_config={
            "type": "json",
            "title": f"{sub_agent_instance.name} Input",
            "icon": "document_text",
            "expandable": True,
            "start_expanded": False
        }
    )
    yield input_chunk
    
    # Call the sub-agent and yield all its chunks
    response = sub_agent_instance.run(
        message=message,
        conversation_id=conversation_id,
        message_id=message_id,
        history=conversation_history,
        parent_call_id=parent_call_id,
        call_id=call_id,
        **framework_kwargs
    )
    
    # FIXED: Yield from the async generator instead of yielding the generator itself
    async for chunk in response:
        yield chunk
```

### 5.4 Result Processing for Sub-Agents
The ToolExecutor processes sub-agent results specially:

```python
# tool_executor.py:599-629 (_process_sub_agent_result)
async def _process_sub_agent_result(
    self,
    result: AsyncGenerator,
    tool_instance: 'BaseTool',
    tool_name: str,
    llm_tool_call_id: str
) -> Any:
    """
    Process sub-agent results - pass through chunks and extract final response.
    Sub-agents handle their own START/INPUT/RESULT/END streaming.
    Uses _is_final_response flag for reliable result extraction.
    """
    final_response = f"Sub-agent {tool_name} completed successfully"
    
    try:
        async for chunk in result:
            # Pass through sub-agent chunks as-is for UI streaming
            await self._stream_chunk(chunk)
            
            # Look for the final response chunk with metadata flag
            if (chunk.content and 
                isinstance(chunk.content, dict) and 
                chunk.content.get("_is_final_response")):
                extracted_response = chunk.content.get("final_response")
                if extracted_response:
                    final_response = extracted_response
```

**Important**: The ToolExecutor returns only the text summary (final_response) to the agent's conversation history, not the actual data from the sub-agent's tools. This is by design to keep the conversation history manageable.

### 5.5 Final Response Emission
Sub-agents emit a special chunk to indicate their final response:

```python
# base_agent.py:1180-1195 (when reflection is disabled)
# Emit final response chunk for sub-agent extraction BEFORE completion
final_response = self._extract_final_response(conversation_history, assistant_content)
if final_response and context.call_type == ExecutionType.SUB_AGENT:
    yield create_message_chunk(
        context=context,
        stage=ChunkStage.RESULT,
        state=ChunkState.COMPLETE,
        status=ChunkStatus.SUCCESS,
        content={
            "_is_final_response": True,
            "final_response": final_response
        },
        display_config={
            "type": "system",
            "show_in_timeline": False,
        }
    )
```

## 6. Result Serialization

### 6.1 Tool Result Serialization
Tool results are serialized for conversation history:

```python
# serialization.py:107-127 (serialize_tool_result)
def serialize_tool_result(result: Any, tool_name: Optional[str] = None) -> str:
    """
    Serialize a tool result to a string format suitable for conversation history.
    """
    # Handle ToolResponse objects
    if hasattr(result, 'result') and hasattr(result, 'error'):
        if result.error:
            # FIXED: Access error fields through the ErrorInfo object
            return f"Tool '{tool_name or 'unknown'}' failed: {result.error.message} (Type: {result.error.type})"
        else:
            # Recursively serialize the actual result
            return serialize_tool_result(result.result, tool_name)
```

## 7. Chunk Emission Patterns

### 7.1 Regular Tool Chunks
For regular tools, the ToolExecutor emits:
- START chunk (tool container)
- INPUT chunk (tool arguments)
- Tool's own chunks (if streamable)
- RESULT chunk (tool output)
- END chunk (tool container)

### 7.2 Sub-Agent Chunks
For sub-agents, the pattern is different:
- **ToolExecutor emits NO chunks** (skips START/END)
- **Sub-agent wrapper emits INPUT chunk only**
- **Sub-agent itself emits full chunk lifecycle**:
  - START (agent container)
  - Internal tool chunks (if any)
  - RESULT chunks (assistant response)
  - Final response chunk (with _is_final_response flag)
  - END (agent container)

## 8. Important Implementation Notes

### 8.1 Async Generator Handling
The sub-agent wrapper must properly yield from the async generator:
```python
# WRONG (causes 'async_generator' object has no attribute errors):
yield response

# CORRECT:
async for chunk in response:
    yield chunk
```

### 8.2 Error Object Access
When accessing error information, use the ErrorInfo object fields:
```python
# WRONG:
result.error_type  # AttributeError

# CORRECT:
result.error.type
result.error.message
```

### 8.3 Capability Settings
Frontend capability settings should be initialized as explicit boolean values:
```typescript
// WRONG (causes confusion with falsy checks):
const enablePlanning = ref<boolean | null>(null)

// CORRECT:
const enablePlanning = ref<boolean>(false)
```

This ensures the backend receives explicit true/false values rather than null, preventing unintended use of agent defaults.

## 9. Complete Flow Example with Recent Fixes

Here's the complete flow for a sub-agent call with all recent fixes applied:

1. **User sends message** to `/api/chat` with explicit capability settings (all `false` by default)
2. **MasterAgent.run()** is called and enters the main conversation loop
3. **LLM turn processing**: The agent calls `_process_llm_turn()` to get LLM's decision
4. **LLM decides to call SalesforceAgent** (registered as a tool)
5. **ToolExecutor.execute_tool()** is called
6. **Sub-agent detection**: Detects it's a SUB_AGENT type
7. **Sub-agent wrapper execution**:
   - Wrapper yields INPUT chunk
   - Calls `sub_agent.run()`
   - **Correctly yields from async generator**: `async for chunk in response: yield chunk`
8. **Sub-agent execution**:
   - Yields its own chunks (START, PROGRESS, RESULT, END)
   - Emits final response chunk with `_is_final_response` flag
9. **Result processing**:
   - ToolExecutor extracts text summary from final response
   - Returns text summary (not full data) to MasterAgent's conversation history
10. **Serialization**: Results are serialized correctly accessing `error.message` and `error.type`
11. **MasterAgent continues**: Makes another LLM turn to process sub-agent results
12. **Final response**: MasterAgent yields its final response to the user
13. **API layer**: Streams or aggregates chunks based on `request.stream`

Key points from debugging:
- The MasterAgent MUST make at least one LLM turn before any tools can be called
- Sub-agents handle their own complete chunk lifecycle
- Tool results in conversation history are text summaries, not raw data
- Capability settings must be explicit booleans, not null values
- Async generators must be properly yielded from, not yielded directly 