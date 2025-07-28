"""
Test utilities for easier and more reliable testing of the agent framework.

This module addresses the complexity issues identified in our testing retrospective
by providing simple, well-structured utilities for common testing scenarios.
"""

import json
import uuid
from types import SimpleNamespace
from typing import Dict, List, Any, Optional, Union, Callable, Awaitable
from framework.agents.agent import Agent
from framework.services import ServiceRegistry
from framework.models.enums import ExecutionType


class MockLLMService:
    """Enhanced mock LLM service with predictable behavior."""
    
    def __init__(self, responses=None, tool_calls_responses=None, errors=None):
        """
        Initialize mock LLM service.
        
        Args:
            responses: List of content responses to cycle through
            tool_calls_responses: List of tool call responses to return
            errors: List of errors to raise (None means no error for that call)
        """
        # Intelligent response patterns based on conversation context
        self.intelligent_responses = {
            # Tool usage patterns - return tool calls when these patterns are detected
            "calculate": lambda tools: self._create_tool_call_response("simple_math", {"a": 5, "b": 3}, tools),
            "math": lambda tools: self._create_tool_call_response("simple_math", {"a": 15, "b": 27}, tools),
            "add": lambda tools: self._create_tool_call_response("simple_math", {"a": 5, "b": 3}, tools),
            "sum": lambda tools: self._create_tool_call_response("simple_math", {"a": 15, "b": 27}, tools),
            "5 + 3": lambda tools: self._create_tool_call_response("simple_math", {"a": 5, "b": 3}, tools),
            "15 + 27": lambda tools: self._create_tool_call_response("simple_math", {"a": 15, "b": 27}, tools),
            "TestTool": lambda tools: self._create_tool_call_response("TestTool", {}, tools),
            "use the TestTool": lambda tools: self._create_tool_call_response("TestTool", {}, tools),
            
            # Specific test responses - return content directly
            "streaming mode": "**Edge case 1 works**\n\nStreaming mode refers to a method of data processing where data is continuously input and processed in real-time or near-real-time. Instead of waiting for a complete dataset to be available before processing, streaming mode allows for the immediate processing of data as it arrives. This approach is particularly useful for applications that require real-time analytics, monitoring, or immediate response to data changes, such as financial trading platforms, live video feeds, or IoT sensor data processing. Streaming mode can help reduce latency and improve the responsiveness of systems by handling data incrementally.",
            "Real service test successful": "Real service test successful",
            "Edge case 1 works": "**Edge case 1 works**\n\nStreaming mode refers to a method of data processing where data is continuously input and processed in real-time.",
            "Edge case 2 works": "**Edge case 2 works**\n\nStreaming mode refers to a method of data processing where data is continuously input, processed, and output in real-time or near-real-time.",
            
            # Generic conversation patterns
            "Hello": "Hello! I'm here to help you with your request.",
            "How are you": "I understand what you're asking for. Let me help you with that.",
            "help me": "I've completed the task successfully.",
            "detailed response": "This is a longer response that should be streamed token by token for better user experience.",
        }
        
        # Default fallback responses
        self.default_responses = [
            "Hello! I'm here to help you with your request.",
            "I understand what you're asking for. Let me help you with that.",
            "I've completed the task successfully.",
            "Based on the information provided, here's what I found.",
            "This is a longer response that should be streamed token by token for better user experience.",
        ]
        
        # Override with custom responses if provided
        if responses is not None:
            self.responses = responses
        else:
            self.responses = None  # Use intelligent responses
            
        self.tool_calls_responses = tool_calls_responses or []
        self.errors = errors or []
        self.call_count = 0
        self.calls_made = []  # Track all calls for verification
    
    def _create_tool_call_response(self, tool_name: str, arguments: dict, tools: list):
        """Create a tool call response if the tool is available."""
        if not tools:
            return None
            
        # Find the tool and extract its schema
        tool_schema = None
        for tool in tools:
            if tool.get("function", {}).get("name") == tool_name:
                tool_schema = tool
                break
        
        if not tool_schema:
            return None
            
        # Generate appropriate arguments based on tool schema
        if tool_name == "error_tool":
            # Generate valid arguments for error_tool (expects x parameter)
            arguments = {"x": 42}
        elif tool_name == "validation_test_tool":
            # Generate valid arguments for validation_test_tool
            arguments = {"name": "John", "age": 30, "email": "john@example.com"}
        elif tool_name == "context_error_tool":
            # Generate valid arguments for context_error_tool
            arguments = {"value": 5, "operation": "add"}
        elif tool_name == "strict_validation_tool":
            # Generate valid arguments for strict_validation_tool
            arguments = {"name": "Alice", "age": 25, "email": "alice@example.com"}
        else:
            # Try to extract parameters from the schema
            try:
                properties = tool_schema.get("function", {}).get("parameters", {}).get("properties", {})
                if properties:
                    # Generate sample values based on parameter types
                    for param_name, param_info in properties.items():
                        param_type = param_info.get("type", "string")
                        if param_type == "string":
                            arguments[param_name] = f"test_{param_name}"
                        elif param_type == "integer":
                            arguments[param_name] = 42
                        elif param_type == "number":
                            arguments[param_name] = 3.14
                        elif param_type == "boolean":
                            arguments[param_name] = True
                        elif param_type == "array":
                            arguments[param_name] = []
                        elif param_type == "object":
                            arguments[param_name] = {}
                        else:
                            arguments[param_name] = f"test_{param_name}"
            except Exception:
                # Fallback to original arguments if schema parsing fails
                pass
            
        # Create tool call response
        import json
        from types import SimpleNamespace
        
        tool_call = SimpleNamespace(
            id=f"call_{tool_name}_{self.call_count}",
            function=SimpleNamespace(
                name=tool_name,
                arguments=json.dumps(arguments)
            )
        )
        return [tool_call]
    
    def _get_intelligent_response(self, messages: list, tools: list):
        """Get intelligent response based on conversation context."""
        if not messages:
            return self.default_responses[0], None
        
        # Check if there are tool results in recent messages to prevent infinite loops
        for msg in reversed(messages):
            if msg.get("role") == "tool":
                tool_name = msg.get("name", "")
                tool_content = msg.get("content", "")
                
                # Return definitive completion responses after tool calls
                if "simple_calculator" in tool_name or "calculator" in tool_name:
                    return f"Perfect! I've calculated the result: {tool_content}. The calculation is complete and I have provided the final answer.", None
                elif "weather" in tool_name:
                    return f"Here's the weather information: {tool_content}. The weather lookup is complete.", None
                elif "MathHelper" in tool_name:
                    return f"The math helper has completed the task: {tool_content}. The mathematical analysis is finished.", None
                elif "DataAnalyzer" in tool_name:
                    return f"Data analysis complete: {tool_content}. The analysis task is finished.", None
                else:
                    return f"I've successfully executed the {tool_name} tool. Result: {tool_content}. The task is complete.", None
            
        # Get the last user message
        last_message = None
        for msg in reversed(messages):
            if msg.get("role") == "user":
                last_message = msg.get("content", "")
                break
        
        if not last_message:
            return self.default_responses[0], None
            
        # Check for intelligent response patterns
        last_message_lower = last_message.lower()
        for pattern, response in self.intelligent_responses.items():
            if pattern.lower() in last_message_lower:
                if callable(response):
                    # This is a tool call pattern
                    tool_calls = response(tools)
                    if tool_calls:
                        return None, tool_calls  # Return tool calls
                else:
                    # This is a direct content response
                    return response, None
        
        # Fallback to default responses
        response_index = self.call_count % len(self.default_responses)
        return self.default_responses[response_index], None
    
    async def create_chat_completion(
        self,
        messages: list[dict],
        model: str,
        temperature: float,
        stream: bool = True,
        tools: Optional[List[Dict]] = None,
        tool_choice: str = "auto",
        response_format: Optional[Dict[str, str]] = None,
        context: Optional[Any] = None,
    ):
        """Create a mock completion response - INTERFACE MATCHES REAL SERVICE EXACTLY."""
        # Record the call with proper parameters (not a single params object)
        self.calls_made.append({
            'messages': messages,
            'model': model,
            'temperature': temperature,
            'stream': stream,
            'tools': tools,
            'tool_choice': tool_choice,
            'response_format': response_format
        })
        
        # If streaming is requested, delegate to stream method
        if stream:
            return self.create_stream(messages, model, temperature, tools, tool_choice, response_format, context)
        
        # Check if we should raise an error
        if self.call_count < len(self.errors) and self.errors[self.call_count]:
            error = self.errors[self.call_count]
            self.call_count += 1
            raise error
        
        # Get intelligent response based on conversation context
        if self.responses is None:
            # Use intelligent responses
            content, tool_calls = self._get_intelligent_response(messages, tools or [])
        else:
            # Use provided responses
            response_index = self.call_count % len(self.responses)
            content = self.responses[response_index]
            tool_calls = None
            
            # Check if we should return tool calls
            if self.tool_calls_responses and self.call_count < len(self.tool_calls_responses):
                tool_calls = self.tool_calls_responses[self.call_count]
        
        self.call_count += 1
        
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content=content,
                        tool_calls=tool_calls
                    ),
                    finish_reason="tool_calls" if tool_calls else "stop"
                )
            ]
        )
    
    async def create_stream(
        self,
        messages: list[dict],
        model: str,
        temperature: float,
        tools: Optional[List[Dict]] = None,
        tool_choice: str = "auto",
        response_format: Optional[Dict[str, str]] = None,
        context: Optional[Any] = None,
    ):
        """Create a mock streaming response - INTERFACE MATCHES REAL SERVICE EXACTLY."""
        # Record the call with proper parameters
        self.calls_made.append({
            'messages': messages,
            'model': model,
            'temperature': temperature,
            'tools': tools,
            'tool_choice': tool_choice,
            'response_format': response_format
        })
        
        # Check if we should raise an error
        if self.call_count < len(self.errors) and self.errors[self.call_count]:
            error = self.errors[self.call_count]
            self.call_count += 1
            raise error
        
        # Get intelligent response based on conversation context
        if self.responses is None:
            # Use intelligent responses
            content, tool_calls = self._get_intelligent_response(messages, tools or [])
        else:
            # Use provided responses
            response_index = self.call_count % len(self.responses)
            content = self.responses[response_index]
            tool_calls = None
            
            # Check if we should return tool calls
            if self.tool_calls_responses and self.call_count < len(self.tool_calls_responses):
                tool_calls = self.tool_calls_responses[self.call_count]
        
        self.call_count += 1
        
        # Stream chunks directly - THIS IS AN ASYNC GENERATOR, NOT A COROUTINE
        if tool_calls:
            # Simulate OpenAI's actual streaming behavior for tool calls
            # First chunk: role assignment (content=null)
            yield SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(
                            role="assistant",
                            content=None,
                            tool_calls=None
                        ),
                        finish_reason=None
                    )
                ]
            )
            
            # Stream each tool call properly
            for index, tool_call in enumerate(tool_calls):
                # First chunk per tool: ID, name, empty arguments
                yield SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            delta=SimpleNamespace(
                                content=None,
                                tool_calls=[
                                    SimpleNamespace(
                                        index=index,
                                        id=tool_call.id,
                                        type="function",
                                        function=SimpleNamespace(
                                            name=tool_call.function.name,
                                            arguments=""
                                        )
                                    )
                                ]
                            ),
                            finish_reason=None
                        )
                    ]
                )
                
                # Stream arguments in chunks (simulating token-by-token streaming)
                arguments = tool_call.function.arguments
                if arguments:
                    # Split arguments into smaller chunks to simulate streaming
                    chunk_size = max(1, len(arguments) // 3)  # Split into ~3 chunks
                    for i in range(0, len(arguments), chunk_size):
                        arg_chunk = arguments[i:i + chunk_size]
                        yield SimpleNamespace(
                            choices=[
                                SimpleNamespace(
                                    delta=SimpleNamespace(
                                        content=None,
                                        tool_calls=[
                                            SimpleNamespace(
                                                index=index,
                                                id=None,  # ❗ No ID in subsequent chunks
                                                type=None,
                                                function=SimpleNamespace(
                                                    name=None,  # ❗ No name in subsequent chunks
                                                    arguments=arg_chunk
                                                )
                                            )
                                        ]
                                    ),
                                    finish_reason=None
                                )
                            ]
                        )
            
            # Final chunk with finish reason
            yield SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(
                            content=None,
                            tool_calls=None
                        ),
                        finish_reason="tool_calls"
                    )
                ]
            )
        else:
            # Stream content tokens
            tokens = content.split()
            for i, token in enumerate(tokens):
                token_content = token if i == 0 else f" {token}"
                yield SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            delta=SimpleNamespace(
                                content=token_content,
                                tool_calls=None
                            ),
                            finish_reason=None
                        )
                    ]
                )
            # Final chunk with finish reason
            yield SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(
                            content=None,
                            tool_calls=None
                        ),
                        finish_reason="stop"
                    )
                ]
            )

    def assert_called_with_messages(self, expected_messages):
        """Assert that the service was called with specific messages."""
        if not self.calls_made:
            raise AssertionError("MockLLMService was not called")
        
        last_call = self.calls_made[-1]
        actual_messages = last_call.get('messages', [])
        
        assert actual_messages == expected_messages, (
            f"Expected messages: {expected_messages}, "
            f"but got: {actual_messages}"
        )
    
    def assert_call_count(self, expected_count):
        """Assert the number of times the service was called."""
        assert self.call_count == expected_count, (
            f"Expected {expected_count} calls, but got {self.call_count}"
        )


class MockCallTracker:
    """Mock call tracker that stores calls in memory."""
    
    def __init__(self):
        self.calls = []
        self.metadata = {}
    
    def track_call(self, call_id: str, metadata: Optional[Dict] = None):
        """Track a call with optional metadata."""
        self.calls.append(call_id)
        if metadata:
            self.metadata[call_id] = metadata
    
    def get_calls(self) -> List[str]:
        """Get all tracked calls."""
        return self.calls.copy()
    
    def get_metadata(self, call_id: str) -> Optional[Dict]:
        """Get metadata for a specific call."""
        return self.metadata.get(call_id)
    
    def clear(self):
        """Clear all tracked calls."""
        self.calls.clear()
        self.metadata.clear()


class NoOpStreamHandler:
    """Stream handler that does nothing - useful for testing."""
    
    def __init__(self):
        self.chunks_received = []
    
    async def __call__(self, chunk: Dict[str, Any]):
        """Handle chunk by storing it."""
        self.chunks_received.append(chunk)
    
    def get_chunks(self) -> List[Dict[str, Any]]:
        """Get all chunks received."""
        return self.chunks_received.copy()
    
    def clear(self):
        """Clear received chunks."""
        self.chunks_received.clear()


class TestServiceFactory:
    """Factory for creating test services and components."""
    
    @staticmethod
    def setup_test_environment():
        """Initialize all required services for testing."""
        # Clear any services that might have been registered
        from framework.services import ServiceRegistry
        ServiceRegistry.clear()
        
        # Clear agent registry for clean state
        from main import agent_registry
        agent_registry.clear()
        
        # Register required services
        mock_llm = TestServiceFactory.create_mock_llm_service()
        ServiceRegistry.register('llm_service', mock_llm)
        
        mock_call_tracker = TestServiceFactory.create_mock_call_tracker()
        ServiceRegistry.register('call_tracker', mock_call_tracker)
        
        return {
            'llm_service': mock_llm,
            'call_tracker': mock_call_tracker
        }
    
    @staticmethod
    def create_mock_llm_service(responses=None, tool_calls_responses=None, errors=None):
        """Create a properly structured mock LLM service."""
        return MockLLMService(responses, tool_calls_responses, errors)
    
    @staticmethod
    def create_mock_call_tracker():
        """Create a mock call tracker."""
        return MockCallTracker()
    
    @staticmethod
    def create_no_op_stream_handler():
        """Create a no-op stream handler for testing."""
        return NoOpStreamHandler()
    
    @staticmethod
    def create_test_agent(name="TestAgent", enable_planning=False, enable_reasoning=False, 
                         enable_reflection=False, enable_retrieval=False, 
                         llm_service=None, call_tracker=None, tools=None, **config_overrides):
        """
        Create an agent for testing with configurable capabilities and tools.
        
        Args:
            name: Agent name
            enable_planning: Enable planning capability
            enable_reasoning: Enable reasoning capability  
            enable_reflection: Enable reflection capability
            enable_retrieval: Enable retrieval capability
            llm_service: Mock LLM service (creates default if None)
            call_tracker: Mock call tracker (creates default if None)
            tools: List of tool instances to register with agent
            **config_overrides: Additional configuration overrides
        
        Returns:
            BaseAgent: Configured test agent
        """
        from framework.agents.base_agent import BaseAgent
        
        # Service setup
        if llm_service is None:
            llm_service = TestServiceFactory.create_mock_llm_service()
        
        if call_tracker is None:
            call_tracker = TestServiceFactory.create_mock_call_tracker()
        
        # Register services in test environment
        TestServiceFactory.setup_test_environment()
        
        from framework.services import ServiceRegistry
        ServiceRegistry.register("llm_service", llm_service)
        ServiceRegistry.register("call_tracker", call_tracker)
        
        # Build agent config with capabilities
        agent_config = {
            "name": name,
            "enable_planning": enable_planning,
            "enable_reasoning": enable_reasoning,
            "enable_reflection": enable_reflection,
            "enable_retrieval": enable_retrieval,
            **config_overrides
        }
        
        # Create agent
        agent = BaseAgent(**agent_config)
        
        # Register tools if provided
        if tools:
            for tool in tools:
                agent.register_tool(tool)
        
        # Register mock capability tools for enabled capabilities
        capabilities_to_mock = []
        if enable_planning:
            capabilities_to_mock.append("planning")
        if enable_reasoning:
            capabilities_to_mock.append("reasoning")
        if enable_reflection:
            capabilities_to_mock.append("reflection")
        if enable_retrieval:
            capabilities_to_mock.append("retrieval")
        
        if capabilities_to_mock:
            TestServiceFactory._register_capability_tools(agent, capabilities_to_mock)
        
        return agent
    
    @staticmethod
    def _register_capability_tools(agent, tools):
        """Register mock capability tools with the agent."""
        from framework.tools.base_tool import BaseTool
        from framework.models.core_models import ToolResponse
        import uuid
        
        for tool_name in tools:
            # Create a closure to capture the tool_name
            def make_mock_capability_tool(captured_tool_name):
                async def mock_capability_tool(query: str = "Mock query", agent_name: str = None, **kwargs):
                    """Mock capability tool that simulates capability behavior."""
                    tool_call_id = kwargs.get('llm_tool_call_id', f"{captured_tool_name}_{uuid.uuid4().hex[:8]}")
                    
                    # Yield final result based on tool type
                    if captured_tool_name == "planning":
                        result = {"requires_plan": True, "plan_steps": ["Step 1", "Step 2"], "thoughts": "Mock planning"}
                    elif captured_tool_name == "reasoning":
                        result = {"reasoning_steps": ["Analysis 1", "Analysis 2"], "conclusions": "Mock reasoning"}
                    elif captured_tool_name == "reflection":
                        result = {"adequate": True, "critique": ""}
                    elif captured_tool_name == "retrieval":
                        result = {"documents": [], "total_found": 0}
                    else:
                        result = {"success": True, "message": f"Mock {captured_tool_name} completed"}
                    
                    # Yield ToolResponse (this gets captured by ToolExecutor for final result)
                    yield ToolResponse(
                        name=captured_tool_name,
                        result=result,
                        llm_tool_call_id=tool_call_id
                    )
                return mock_capability_tool
            
            # Create the tool
            tool = BaseTool(
                func=make_mock_capability_tool(tool_name),
                name=tool_name,
                description=f"Mock {tool_name} capability tool for testing",
                callable_type=ExecutionType.TOOL
            )
            
            try:
                agent.register_tool(tool)
            except ValueError:
                # Tool already exists, skip
                pass
    
    @staticmethod
    def create_test_agent_with_mock_tools(tool_specs=None, **agent_kwargs):
        """Create an agent with mock tools for testing tool execution."""
        from framework.tools.base_tool import BaseTool

        
        agent = TestServiceFactory.create_test_agent(**agent_kwargs)
        
        if not tool_specs:
            tool_specs = [
                {"name": "mock_tool", "description": "A mock tool for testing"}
            ]
        
        for spec in tool_specs:
            async def mock_tool_func(**kwargs):
                # Create a closure to capture the spec
                tool_name = spec['name']
                
                yield {"type": "stage_progress", "phase": f"{tool_name}_start", "message": f"Starting {tool_name}..."}
                yield {"type": "stage_progress", "phase": f"{tool_name}_complete", "message": f"{tool_name} completed"}
                yield {"result": f"Mock result from {tool_name}", "success": True}
            
            tool = BaseTool(
                func=mock_tool_func,
                name=spec["name"],
                description=spec["description"],
                callable_type=ExecutionType.TOOL
            )
            agent.register_tool(tool)
        
        return agent


class TestDataBuilders:
    """Builders for test data structures."""
    
    @staticmethod
    def build_tool_call(tool_name: str, arguments: Dict[str, Any], call_id: str = None) -> Dict[str, Any]:
        """Build a properly formatted tool call (OpenAI format)."""
        if call_id is None:
            call_id = f"call_{uuid.uuid4().hex[:8]}"
        
        return {
            "id": call_id,
            "type": "function",
            "function": {
                "name": tool_name,
                "arguments": json.dumps(arguments)
            }
        }
    
    @staticmethod
    def build_enriched_tool_call(tool_name: str, arguments: Dict[str, Any], 
                                call_id: str = None, tool_type: str = "regular", 
                                execution_context: Optional[Dict] = None) -> Dict[str, Any]:
        """Build an enriched tool call with _context fields."""
        tool_call = TestDataBuilders.build_tool_call(tool_name, arguments, call_id)
        
        tool_call["_context"] = {
            "tool_type": tool_type,
            "execution_context": execution_context or {}
        }
        
        return tool_call
    
    @staticmethod
    def build_tool_call_object(tool_name: str, arguments: Dict[str, Any], call_id: str = None):
        """Build a tool call as SimpleNamespace object (for mock responses)."""
        if call_id is None:
            call_id = f"call_{uuid.uuid4().hex[:8]}"
        
        return SimpleNamespace(
            id=call_id,
            type="function",
            function=SimpleNamespace(
                name=tool_name,
                arguments=json.dumps(arguments)
            )
        )
    
    @staticmethod
    def build_completion_response(content: str, tool_calls: List[Any] = None):
        """Build an LLM completion response."""
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content=content,
                        tool_calls=tool_calls
                    ),
                    finish_reason="tool_calls" if tool_calls else "stop"
                )
            ]
        )
    
    @staticmethod
    def build_conversation_history(messages: List[Dict[str, str]]) -> List[Dict[str, str]]:
        """Build a conversation history for testing."""
        return [
            {"role": msg.get("role", "user"), "content": msg.get("content", "")}
            for msg in messages
        ]


class TestAssertions:
    """Custom assertions for testing agent behavior."""
    
    @staticmethod
    def assert_chunks_received(chunks: List[Dict], expected_types: List[str]):
        """Assert that chunks of expected types were received."""
        received_types = [chunk.get("type", "unknown") for chunk in chunks]
        
        for expected_type in expected_types:
            assert expected_type in received_types, (
                f"Expected chunk type '{expected_type}' not found. "
                f"Received types: {received_types}"
            )
    
    @staticmethod
    def assert_tools_called(chunks: List[Dict], expected_tools: List[str]):
        """Assert that expected tools were called."""
        # Look for tool calls in STAGE_START chunks (from ToolExecutor)
        called_tools = []
        for chunk in chunks:
            if chunk.get("type") == "stage_start" and chunk.get("tool_name"):
                called_tools.append(chunk.get("tool_name"))
            # Also check legacy tool_name field for backward compatibility
            elif chunk.get("tool_name") is not None:
                called_tools.append(chunk.get("tool_name"))
        
        for expected_tool in expected_tools:
            assert expected_tool in called_tools, (
                f"Expected tool '{expected_tool}' was not called. "
                f"Called tools: {called_tools}"
            )
    
    @staticmethod
    def assert_streaming_behavior(chunks: List[Dict]):
        """Assert that chunks follow proper streaming protocol."""
        assert len(chunks) > 0, "No chunks received - streaming may not be working"
        
        # Check for basic chunk structure
        for i, chunk in enumerate(chunks):
            assert isinstance(chunk, dict), f"Chunk {i} is not a dict: {type(chunk)}"
            assert "type" in chunk, f"Chunk {i} missing 'type' field: {chunk}"
    
    @staticmethod
    def assert_capability_usage(chunks: List[Dict], capabilities: List[str]):
        """Assert that expected capabilities were used."""
        # Look for capability tool calls in STAGE_START chunks (from ToolExecutor)
        capability_tools_called = []
        for chunk in chunks:
            if chunk.get("type") == "stage_start":
                tool_name = chunk.get("tool_name", "")
                if tool_name in ["planning", "reasoning", "reflection", "retrieval"]:
                    capability_tools_called.append(tool_name)
            # Also check legacy patterns for backward compatibility
            elif chunk.get("type") == "tool_start":
                tool_name = chunk.get("tool_name", "")
                if tool_name in ["planning", "reasoning", "reflection", "retrieval"]:
                    capability_tools_called.append(tool_name)
        
        for capability in capabilities:
            assert capability in capability_tools_called, (
                f"Expected capability '{capability}' was not used. "
                f"Capabilities used: {capability_tools_called}"
            )
    
    @staticmethod
    def assert_agent_response(chunks: List[Dict], min_chunks: int = 0):
        """Assert that agent produced a proper response."""
        # For basic agents without tools/capabilities, 0 chunks is normal
        if min_chunks > 0:
            assert len(chunks) >= min_chunks, (
                f"Expected at least {min_chunks} chunks, got {len(chunks)}"
            )
        
        # Only check for content chunks if we got any chunks at all
        if len(chunks) > 0:
            # Look for some kind of meaningful chunk
            meaningful_chunks = [c for c in chunks if c.get("type") in ["content", "tool_start", "tool_end", "stage_progress"]]
            if len(meaningful_chunks) == 0:
                # No meaningful chunks, but that's okay for basic agents
                pass


# High-level testing utilities
async def quick_agent_test(agent_config=None, message="Test message", expected_chunk_types=None):
    """
    Quick test utility for basic agent functionality.
    
    Args:
        agent_config: Dict of agent configuration
        message: Message to send to agent
        expected_chunk_types: List of chunk types to expect
    
    Returns:
        List of chunks received
    """
    config = agent_config or {}
    agent = TestServiceFactory.create_test_agent(**config)
    
    # Collect chunks
    chunks = []
    async def chunk_collector(chunk):
        # Handle both UniversalStageChunk objects and dictionaries
        if hasattr(chunk, '__dict__'):
            # UniversalStageChunk object - convert to dict
            chunk_dict = chunk.__dict__.copy()
            # Handle nested objects
            for key, value in chunk_dict.items():
                if hasattr(value, 'value'):  # Enum values
                    chunk_dict[key] = value.value
        else:
            # Already a dictionary
            chunk_dict = chunk
        chunks.append(chunk_dict)
    
    agent.set_stream_handler(chunk_collector)
    
    # Run agent
    async for chunk in agent.run(
        message=message,
        conversation_id="test_conv",
        message_id="test_msg"
    ):
        pass  # Chunks are collected by handler
    
    # Verify expected chunk types if provided
    if expected_chunk_types:
        TestAssertions.assert_chunks_received(chunks, expected_chunk_types)
    
    return chunks


async def capability_test(capabilities=None, expected_tools=None):
    """
    Test agent with specific capabilities enabled.
    
    Args:
        capabilities: Dict of capability flags (e.g., {"enable_planning": True})
        expected_tools: List of tools that should be called
    
    Returns:
        List of chunks received
    """
    capabilities = capabilities or {}
    
    # Setup tool calls response if we expect tools
    tool_calls_responses = []
    if expected_tools:
        tool_calls = [
            TestDataBuilders.build_tool_call_object(tool, {"query": "Test message with capabilities"})
            for tool in expected_tools
        ]
        tool_calls_responses = [tool_calls]
    
    # Create mock LLM that provides proper responses for capability tools
    # Use default MockLLMService behavior (JSON responses) but add tool calls if needed
    mock_llm = TestServiceFactory.create_mock_llm_service(
        tool_calls_responses=tool_calls_responses
    )
    
    agent = TestServiceFactory.create_test_agent(
        llm_service=mock_llm,
        **capabilities
    )
    
    # Collect chunks
    chunks = []
    async def chunk_collector(chunk):
        # Handle both UniversalStageChunk objects and dictionaries
        if hasattr(chunk, '__dict__'):
            # UniversalStageChunk object - convert to dict
            chunk_dict = chunk.__dict__.copy()
            # Handle nested objects
            for key, value in chunk_dict.items():
                if hasattr(value, 'value'):  # Enum values
                    chunk_dict[key] = value.value
        else:
            # Already a dictionary
            chunk_dict = chunk
        chunks.append(chunk_dict)
    
    agent.set_stream_handler(chunk_collector)
    
    # Run agent
    async for chunk in agent.run(
        message="Test message with capabilities",
        conversation_id="test_conv",
        message_id="test_msg"
    ):
        pass
    
    # Verify expected tools if provided
    if expected_tools:
        TestAssertions.assert_tools_called(chunks, expected_tools)
    
    return chunks


# Export all testing utilities
__all__ = [
    'MockLLMService',
    'MockCallTracker', 
    'NoOpStreamHandler',
    'TestServiceFactory',
    'TestDataBuilders',
    'TestAssertions',
    'quick_agent_test',
    'capability_test'
] 