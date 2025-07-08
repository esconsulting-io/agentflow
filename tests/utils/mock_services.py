"""
Mock service implementations for testing.

This module provides intelligent mock services that closely replicate
real service behavior for reliable testing.
"""

import json
from types import SimpleNamespace
from typing import Dict, List, Any, Optional


class MockLLMService:
    """Enhanced mock LLM service with intelligent, context-aware responses."""
    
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
            
        # Check if the requested tool is available
        tool_found = False
        for tool in tools:
            if tool.get("function", {}).get("name") == tool_name:
                tool_found = True
                break
        
        if not tool_found:
            return None
            
        # Create tool call response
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
        
        # Check if there are tool results in recent messages
        # This prevents infinite loops by providing final responses after tool calls
        for msg in reversed(messages):
            if msg.get("role") == "tool":
                # Found a tool result, provide a final response based on the tool result
                tool_name = msg.get("name", "")
                tool_content = msg.get("content", "")
                
                if "simple_calculator" in tool_name or "math" in tool_name:
                    return f"Great! I've calculated the result for you: {tool_content}. The calculation is complete.", None
                elif "weather" in tool_name:
                    return f"Here's the weather information: {tool_content}. Is there anything else you'd like to know?", None
                elif "data_analyzer" in tool_name:
                    return f"I've analyzed the data for you: {tool_content}. The analysis is complete.", None
                else:
                    return f"I've successfully executed the {tool_name} tool. The result is: {tool_content}", None
            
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
        tools: list[dict] | None = None,
        tool_choice: str = "auto",
        response_format: dict[str, str] | None = None,
    ):
        """Create a mock completion response - INTERFACE MATCHES REAL SERVICE EXACTLY."""
        # Record the call with proper parameters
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
            return self.create_stream(messages, model, temperature, tools, tool_choice, response_format)
        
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
        tools: list[dict] | None = None,
        tool_choice: str = "auto",
        response_format: dict[str, str] | None = None,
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
                
                # Stream arguments in chunks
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
                                                id=None,
                                                type=None,
                                                function=SimpleNamespace(
                                                    name=None,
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
            # Stream content token by token
            if content:
                chunks = content.split(" ")
            else:
                chunks = []
            for chunk in chunks:
                yield SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            delta=SimpleNamespace(
                                content=chunk + " " if chunk != chunks[-1] else chunk,
                                tool_calls=None
                            ),
                            finish_reason=None
                        )
                    ]
                )
            
            # Final chunk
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