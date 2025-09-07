"""
Enhanced Mock Service

This module provides a more realistic mock LLM service that better simulates
real LLM behavior, including making imperfect tool calls that can expose
parameter validation errors and other issues.
"""

import asyncio
import json
import random
from types import SimpleNamespace
from typing import Dict, List, Any, Optional, Union, Callable
from dataclasses import dataclass


@dataclass
class MockBehaviorConfig:
    """Configuration for mock service behavior."""
    # Tool calling behavior
    make_imperfect_tool_calls: bool = True
    missing_parameter_rate: float = 0.3  # 30% chance of missing a parameter
    wrong_parameter_type_rate: float = 0.2  # 20% chance of wrong parameter type
    extra_parameter_rate: float = 0.1  # 10% chance of adding extra parameters
    
    # Response behavior
    variable_response_length: bool = True
    simulate_streaming_delays: bool = True
    include_reasoning: bool = True
    
    # Error simulation
    simulate_network_errors: bool = False
    network_error_rate: float = 0.05  # 5% chance of network error
    simulate_rate_limits: bool = False
    rate_limit_rate: float = 0.02  # 2% chance of rate limit


class EnhancedMockLLMService:
    """
    Enhanced mock LLM service that better simulates real LLM behavior.
    
    This service intentionally makes imperfect tool calls and responses
    to expose issues that would occur with real LLM services.
    """
    
    def __init__(
        self,
        responses: Optional[List[str]] = None,
        tool_calls_responses: Optional[List[Any]] = None,
        errors: Optional[List[Exception]] = None,
        behavior_config: Optional[MockBehaviorConfig] = None
    ):
        self.responses = responses
        self.tool_calls_responses = tool_calls_responses or []
        self.errors = errors or []
        self.behavior_config = behavior_config or MockBehaviorConfig()
        self.call_count = 0
        self.calls_made = []
        
        # Enhanced response patterns that simulate real LLM behavior
        self.realistic_responses = {
            # Tool usage patterns with realistic mistakes
            "calculate": self._create_imperfect_calculator_call,
            "math": self._create_imperfect_calculator_call,
            "analyze": self._create_imperfect_analyzer_call,
            "data": self._create_imperfect_analyzer_call,
            "research": self._create_imperfect_research_call,
            "process": self._create_imperfect_processor_call,
            
            # Conversation patterns
            "hello": "Hello! I'm here to help you with your request. What would you like me to do?",
            "help": "I'd be happy to help! Let me analyze your request and see what tools I can use.",
            "plan": "Let me create a comprehensive plan for this task. I'll break it down into steps.",
            "analyze": "I'll analyze this data for you. Let me use the appropriate tools to get insights.",
        }
    
    def _create_imperfect_calculator_call(self, tools: List[Dict]) -> Optional[List[SimpleNamespace]]:
        """Create a calculator tool call with potential errors."""
        if not tools:
            return None
        
        # Find calculator tool
        calc_tool = None
        for tool in tools:
            if "calculator" in tool.get("function", {}).get("name", "").lower():
                calc_tool = tool
                break
        
        if not calc_tool:
            return None
        
        # Create potentially imperfect tool call
        tool_name = calc_tool["function"]["name"]
        
        # Base arguments
        args = {"operation": "add", "a": 5, "b": 3}
        
        # Introduce errors based on configuration
        if self.behavior_config.make_imperfect_tool_calls:
            # Missing parameter error
            if random.random() < self.behavior_config.missing_parameter_rate:
                if random.choice([True, False]):
                    args.pop("a", None)  # Remove required parameter
                else:
                    args.pop("b", None)  # Remove required parameter
            
            # Wrong parameter type error
            if random.random() < self.behavior_config.wrong_parameter_type_rate:
                if "a" in args:
                    args["a"] = "not_a_number"  # Wrong type
            
            # Extra parameter error
            if random.random() < self.behavior_config.extra_parameter_rate:
                args["extra_param"] = "unexpected"
        
        tool_call = SimpleNamespace(
            id=f"call_{tool_name}_{self.call_count}",
            function=SimpleNamespace(
                name=tool_name,
                arguments=json.dumps(args)
            )
        )
        
        return [tool_call]
    
    def _create_imperfect_analyzer_call(self, tools: List[Dict]) -> Optional[List[SimpleNamespace]]:
        """Create an analyzer tool call with potential errors."""
        if not tools:
            return None
        
        # Find analyzer tool
        analyzer_tool = None
        for tool in tools:
            if "analyzer" in tool.get("function", {}).get("name", "").lower():
                analyzer_tool = tool
                break
        
        if not analyzer_tool:
            return None
        
        tool_name = analyzer_tool["function"]["name"]
        
        # Create potentially imperfect arguments
        args = {"analysis_type": "trends"}
        
        # Introduce common real-world errors
        if self.behavior_config.make_imperfect_tool_calls:
            # Missing required 'data' parameter (common in real LLM calls)
            if random.random() < self.behavior_config.missing_parameter_rate:
                # Don't include 'data' parameter
                pass
            else:
                args["data"] = [{"quarter": "Q1", "revenue": 125000}]
            
            # Wrong parameter structure
            if random.random() < self.behavior_config.wrong_parameter_type_rate:
                args["data"] = "invalid_data_structure"  # Should be List[Dict]
        
        tool_call = SimpleNamespace(
            id=f"call_{tool_name}_{self.call_count}",
            function=SimpleNamespace(
                name=tool_name,
                arguments=json.dumps(args)
            )
        )
        
        return [tool_call]
    
    def _create_imperfect_research_call(self, tools: List[Dict]) -> Optional[List[SimpleNamespace]]:
        """Create a research tool call with potential errors."""
        if not tools:
            return None
        
        # Find research-related tool
        research_tool = None
        for tool in tools:
            tool_name = tool.get("function", {}).get("name", "").lower()
            if any(keyword in tool_name for keyword in ["research", "search", "lookup"]):
                research_tool = tool
                break
        
        if not research_tool:
            return None
        
        tool_name = research_tool["function"]["name"]
        
        # Create potentially imperfect arguments
        args = {"query": "market research"}
        
        # Introduce errors
        if self.behavior_config.make_imperfect_tool_calls:
            # Missing required parameters
            if random.random() < self.behavior_config.missing_parameter_rate:
                args.pop("query", None)
            
            # Wrong parameter names
            if random.random() < self.behavior_config.wrong_parameter_type_rate:
                args["search_term"] = args.pop("query", "")  # Wrong parameter name
        
        tool_call = SimpleNamespace(
            id=f"call_{tool_name}_{self.call_count}",
            function=SimpleNamespace(
                name=tool_name,
                arguments=json.dumps(args)
            )
        )
        
        return [tool_call]
    
    def _create_imperfect_processor_call(self, tools: List[Dict]) -> Optional[List[SimpleNamespace]]:
        """Create a processor tool call with potential errors."""
        if not tools:
            return None
        
        # Find processor tool
        processor_tool = None
        for tool in tools:
            tool_name = tool.get("function", {}).get("name", "").lower()
            if any(keyword in tool_name for keyword in ["process", "file", "document"]):
                processor_tool = tool
                break
        
        if not processor_tool:
            return None
        
        tool_name = processor_tool["function"]["name"]
        
        # Create potentially imperfect arguments
        args = {"filename": "report.pdf"}
        
        # Introduce errors
        if self.behavior_config.make_imperfect_tool_calls:
            # Missing required parameters
            if random.random() < self.behavior_config.missing_parameter_rate:
                args.pop("filename", None)
            
            # Invalid file extensions or paths
            if random.random() < self.behavior_config.wrong_parameter_type_rate:
                args["filename"] = 123  # Wrong type, should be string
        
        tool_call = SimpleNamespace(
            id=f"call_{tool_name}_{self.call_count}",
            function=SimpleNamespace(
                name=tool_name,
                arguments=json.dumps(args)
            )
        )
        
        return [tool_call]
    
    def _get_realistic_response(self, messages: List[Dict], tools: List[Dict]) -> tuple[Optional[str], Optional[List[SimpleNamespace]]]:
        """Get realistic response that simulates real LLM behavior."""
        if not messages:
            return "Hello! How can I help you today?", None
        
        # Check for tool results to avoid infinite loops
        for msg in reversed(messages):
            if msg.get("role") == "tool":
                tool_name = msg.get("name", "")
                tool_content = msg.get("content", "")
                
                # Return realistic responses after tool calls
                if "calculator" in tool_name.lower():
                    return f"Based on the calculation result: {tool_content}. Is there anything else you'd like me to calculate?", None
                elif "analyzer" in tool_name.lower():
                    return f"I've analyzed the data: {tool_content}. Let me know if you need further analysis.", None
                else:
                    return f"I've processed that using {tool_name}. The result is: {tool_content}. What would you like to do next?", None
        
        # Get last user message
        last_message = None
        for msg in reversed(messages):
            if msg.get("role") == "user":
                last_message = msg.get("content", "")
                break
        
        if not last_message:
            return "I'm here to help! What would you like me to do?", None
        
        last_message_lower = last_message.lower()
        
        # Check for patterns that should trigger tool calls
        for pattern, response_func in self.realistic_responses.items():
            if pattern in last_message_lower:
                if callable(response_func):
                    # This should create a tool call
                    tool_calls = response_func(tools)
                    if tool_calls:
                        return None, tool_calls
                else:
                    # Direct response
                    return response_func, None
        
        # Default responses with some variability
        default_responses = [
            "I understand your request. Let me work on that for you.",
            "I'll help you with that. Let me analyze what you need.",
            "That's an interesting request. I'll do my best to assist you.",
            "I can help you with that. Let me get started.",
            "I'll work on that right away. Here's what I can do for you:"
        ]
        
        response = random.choice(default_responses)
        
        # Add some reasoning if configured
        if self.behavior_config.include_reasoning:
            response += f"\n\nFirst, let me understand what you're asking for: {last_message[:100]}..."
        
        return response, None
    
    async def create_chat_completion(
        self,
        messages: List[Dict],
        model: str,
        temperature: float,
        stream: bool = True,
        tools: Optional[List[Dict]] = None,
        tool_choice: str = "auto",
        response_format: Optional[Dict[str, str]] = None,
        context: Optional[Any] = None,
        max_tokens: Optional[int] = None,
        **kwargs
    ):
        """Create a mock completion response with realistic behavior."""
        # Record the call
        self.calls_made.append({
            'messages': messages,
            'model': model,
            'temperature': temperature,
            'stream': stream,
            'tools': tools,
            'tool_choice': tool_choice,
            'response_format': response_format,
            'context': context
        })
        
        # Simulate network errors
        if self.behavior_config.simulate_network_errors:
            if random.random() < self.behavior_config.network_error_rate:
                raise ConnectionError("Simulated network error")
        
        # Simulate rate limiting
        if self.behavior_config.simulate_rate_limits:
            if random.random() < self.behavior_config.rate_limit_rate:
                raise Exception("Rate limit exceeded")
        
        # If streaming is requested, delegate to stream method
        if stream:
            return self.create_stream(messages, model, temperature, tools, tool_choice, response_format, context)
        
        # Check if we should raise an error
        if self.call_count < len(self.errors) and self.errors[self.call_count]:
            error = self.errors[self.call_count]
            self.call_count += 1
            raise error
        
        # Get realistic response
        if self.responses is None:
            # Use realistic responses
            content, tool_calls = self._get_realistic_response(messages, tools or [])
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
        messages: List[Dict],
        model: str,
        temperature: float,
        tools: Optional[List[Dict]] = None,
        tool_choice: str = "auto",
        response_format: Optional[Dict[str, str]] = None,
        context: Optional[Any] = None,
        max_tokens: Optional[int] = None,
        **kwargs
    ):
        """Create a mock streaming response with realistic behavior."""
        # Record the call
        self.calls_made.append({
            'messages': messages,
            'model': model,
            'temperature': temperature,
            'tools': tools,
            'tool_choice': tool_choice,
            'response_format': response_format,
            'context': context
        })
        
        # Check if we should raise an error
        if self.call_count < len(self.errors) and self.errors[self.call_count]:
            error = self.errors[self.call_count]
            self.call_count += 1
            raise error
        
        # Get realistic response
        if self.responses is None:
            content, tool_calls = self._get_realistic_response(messages, tools or [])
        else:
            response_index = self.call_count % len(self.responses)
            content = self.responses[response_index]
            tool_calls = None
            
            if self.tool_calls_responses and self.call_count < len(self.tool_calls_responses):
                tool_calls = self.tool_calls_responses[self.call_count]
        
        self.call_count += 1
        
        # Simulate streaming with realistic delays
        if tool_calls:
            # Return tool calls immediately
            chunk = SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(
                            content=None,
                            tool_calls=tool_calls
                        ),
                        finish_reason="tool_calls"
                    )
                ]
            )
            yield chunk
        else:
            # Stream content with variable delays
            if content:
                words = content.split()
                for i, word in enumerate(words):
                    if self.behavior_config.simulate_streaming_delays:
                        # Variable delay to simulate real streaming
                        delay = random.uniform(0.01, 0.05)
                        await asyncio.sleep(delay)
                    
                    chunk = SimpleNamespace(
                        choices=[
                            SimpleNamespace(
                                delta=SimpleNamespace(
                                    content=word + " " if i < len(words) - 1 else word,
                                    tool_calls=None
                                ),
                                finish_reason=None
                            )
                        ]
                    )
                    yield chunk
                
                # Final chunk
                final_chunk = SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            delta=SimpleNamespace(
                                content="",
                                tool_calls=None
                            ),
                            finish_reason="stop"
                        )
                    ]
                )
                yield final_chunk
    
    def assert_called_with_messages(self, expected_messages: List[Dict]):
        """Assert that the service was called with expected messages."""
        if not self.calls_made:
            raise AssertionError("MockLLMService was not called")
        
        last_call = self.calls_made[-1]
        actual_messages = last_call['messages']
        
        if actual_messages != expected_messages:
            raise AssertionError(f"Expected messages {expected_messages}, got {actual_messages}")
    
    def assert_call_count(self, expected_count: int):
        """Assert that the service was called a specific number of times."""
        actual_count = len(self.calls_made)
        if actual_count != expected_count:
            raise AssertionError(f"Expected {expected_count} calls, got {actual_count}")
    
    def get_last_call(self) -> Optional[Dict]:
        """Get the last call made to the service."""
        return self.calls_made[-1] if self.calls_made else None
    
    def reset(self):
        """Reset the service state."""
        self.calls_made = []
        self.call_count = 0 