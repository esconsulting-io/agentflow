"""
Mock services for testing the agent framework.

Provides lightweight mock implementations that replicate the behavior
of real services for testing purposes.
"""

import asyncio
import json
import re
from types import SimpleNamespace
from typing import Any


class MockLLMService:
    """
    Enhanced mock LLM service with intelligent response patterns.
    """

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
            # Specific test responses
            "streaming mode": "**Edge case 1 works**\n\nStreaming mode refers to a method of data processing...",
            "Real service test successful": "Real service test successful",
            "Edge case 1 works": "**Edge case 1 works**\n\nStreaming mode...",
            "Edge case 2 works": "**Edge case 2 works**\n\nStreaming mode...",
            # Generic conversation patterns
            "Hello": "Hello! I'm here to help you with your request.",
            "How are you": "I understand what you're asking for. Let me help you with that.",
            "help me": "I've completed the task successfully.",
            "detailed response": "This is a longer response that should be streamed token by token.",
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
        elif tool_name == "error_prone_tool":
            # Generate valid arguments for error_prone_tool (expects operation parameter)
            arguments = {"operation": "success"}
        elif tool_name == "validation_tool":
            # Generate valid arguments for validation_tool (expects name, age)
            arguments = {"name": "TestUser", "age": 30}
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
            except (ConnectionError, TimeoutError):
                # Fallback to original arguments if schema parsing fails
                pass

        # Create tool call response
        tool_call = SimpleNamespace(
            id=f"call_{tool_name}_{self.call_count}",
            function=SimpleNamespace(name=tool_name, arguments=json.dumps(arguments)),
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
                if "simple_calculator" in tool_name or "math" in tool_name:
                    return (
                        f"Perfect! I've calculated the result: {tool_content}. "
                        "The calculation is complete and I have provided the final answer.",
                        None,
                    )
                elif "weather" in tool_name:
                    return (
                        f"Here's the weather information: {tool_content}. The weather lookup is complete.",
                        None,
                    )
                elif "MathHelper" in tool_name:
                    return (
                        f"The math helper has completed the task: {tool_content}. "
                        "The mathematical analysis is finished.",
                        None,
                    )
                elif "DataAnalyzer" in tool_name:
                    return (
                        f"Data analysis complete: {tool_content}. The analysis task is finished.",
                        None,
                    )
                else:
                    return (
                        f"I've successfully executed the {tool_name} tool. "
                        f"Result: {tool_content}. The task is complete.",
                        None,
                    )

        # Get the last user message
        last_message = None
        for msg in reversed(messages):
            if msg.get("role") == "user":
                content_val = msg.get("content", "")
                # Normalize content to string for robust matching
                if isinstance(content_val, list):
                    # OpenAI-style parts list; join text parts
                    parts = []
                    for part in content_val:
                        if isinstance(part, dict):
                            text = part.get("text") or part.get("content") or ""
                            if isinstance(text, str):
                                parts.append(text)
                        elif isinstance(part, str):
                            parts.append(part)
                    content_val = " ".join(parts)
                elif isinstance(content_val, dict):
                    # Attempt common keys
                    content_val = content_val.get("text") or content_val.get("content") or ""
                last_message = content_val if isinstance(content_val, str) else str(content_val)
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

    async def create_response(
        self,
        messages: list[dict],
        model: str,
        temperature: float,
        stream: bool = True,
        tools: list[dict] | None = None,
        tool_choice: str = "auto",
        response_format: dict[str, str] | None = None,
        max_tokens: int | None = None,
        top_p: float | None = None,
        frequency_penalty: float | None = None,
        presence_penalty: float | None = None,
        stop: list[str] | None = None,
        seed: int | None = None,
        context: Any | None = None,
        _reasoning_effort: str | None = None,
        _tenant_id: str | None = None,
        _response_metadata: dict[str, Any] | None = None,
        **kwargs,
    ):
        """Mock create_response -- delegates to create_chat_completion."""
        return await self.create_chat_completion(
            messages=messages,
            model=model,
            temperature=temperature,
            stream=stream,
            tools=tools,
            tool_choice=tool_choice,
            response_format=response_format,
            context=context,
            max_tokens=max_tokens,
            top_p=top_p,
            frequency_penalty=frequency_penalty,
            presence_penalty=presence_penalty,
            stop=stop,
            seed=seed,
            **kwargs,
        )

    async def create_chat_completion(
        self,
        messages: list[dict],
        model: str,
        temperature: float,
        stream: bool = True,
        tools: list[dict] | None = None,
        tool_choice: str = "auto",
        response_format: dict[str, str] | None = None,
        context: Any | None = None,
        _max_tokens: int | None = None,
        **_kwargs,
    ):
        """Create a mock completion response - matches real service interface exactly."""
        # Record the call
        self.calls_made.append(
            {
                "messages": messages,
                "model": model,
                "temperature": temperature,
                "stream": stream,
                "tools": tools,
                "tool_choice": tool_choice,
                "response_format": response_format,
            }
        )

        # If streaming is requested, delegate to stream method
        if stream:
            return self.create_stream(
                messages,
                model,
                temperature,
                tools,
                tool_choice,
                response_format,
                context,
            )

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
                    message=SimpleNamespace(content=content, tool_calls=tool_calls),
                    finish_reason="tool_calls" if tool_calls else "stop",
                )
            ]
        )

    async def create_stream(
        self,
        messages: list[dict],
        _model: str,
        _temperature: float,
        tools: list[dict] | None = None,
        _tool_choice: str = "auto",
        _response_format: dict[str, str] | None = None,
        _context: Any | None = None,
        _max_tokens: int | None = None,
        **_kwargs,
    ):
        """Create a streaming mock response."""
        # Get the response content and tool calls
        if self.responses is None:
            content, tool_calls = self._get_intelligent_response(messages, tools or [])
        else:
            response_index = self.call_count % len(self.responses)
            content = self.responses[response_index]
            tool_calls = None

            if self.tool_calls_responses and self.call_count < len(self.tool_calls_responses):
                tool_calls = self.tool_calls_responses[self.call_count]

        self.call_count += 1

        # If we have tool calls, yield them first
        if tool_calls:
            for i, tool_call in enumerate(tool_calls):
                chunk = SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            delta=SimpleNamespace(
                                tool_calls=[
                                    SimpleNamespace(
                                        index=i,
                                        id=tool_call.id,
                                        function=SimpleNamespace(
                                            name=tool_call.function.name,
                                            arguments=tool_call.function.arguments,
                                        ),
                                        type="function",
                                    )
                                ]
                            ),
                            finish_reason=None,
                        )
                    ]
                )
                yield chunk
                await asyncio.sleep(0)  # Let other tasks run between deltas, as a network read would

            # Final chunk for tool calls
            final_chunk = SimpleNamespace(
                choices=[SimpleNamespace(delta=SimpleNamespace(), finish_reason="tool_calls")]
            )
            yield final_chunk
            return

        # Stream content if available
        if content:
            # Word-sized chunks that keep the text's own whitespace, so streamed Markdown keeps its lines.
            for chunk_content in re.findall(r"\s*\S+\s*", content) or [content]:
                chunk = SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            delta=SimpleNamespace(content=chunk_content),
                            finish_reason=None,
                        )
                    ]
                )
                yield chunk
                await asyncio.sleep(0)  # Let other tasks run between deltas, as a network read would

        # Final chunk
        final_chunk = SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(), finish_reason="stop")])
        yield final_chunk

    def assert_called_with_messages(self, expected_messages):
        """Assert that the service was called with specific messages."""
        if not self.calls_made:
            raise AssertionError("No calls were made to the mock LLM service")

        last_call = self.calls_made[-1]
        actual_messages = last_call["messages"]

        if actual_messages != expected_messages:
            raise AssertionError(f"Expected messages {expected_messages}, got {actual_messages}")

    def assert_call_count(self, expected_count):
        """Assert that the service was called a specific number of times."""
        actual_count = len(self.calls_made)
        if actual_count != expected_count:
            raise AssertionError(f"Expected {expected_count} calls, got {actual_count}")


class NoOpStreamHandler:
    """Mock stream handler that captures chunks without processing."""

    def __init__(self):
        self.chunks_received = []

    async def __call__(self, chunk: dict[str, Any]):
        """Capture chunk without processing."""
        self.chunks_received.append(chunk)

    def get_chunks(self) -> list[dict[str, Any]]:
        """Get all captured chunks."""
        return self.chunks_received.copy()

    def clear(self):
        """Clear captured chunks."""
        self.chunks_received.clear()
