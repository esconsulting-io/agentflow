#!/usr/bin/env python3
"""
Test Suite: LLM Services
============================================

Tests the LLM service infrastructure including:
1. Retry manager functionality
2. Tool context management
3. OpenAI utilities and integration
4. Error handling and resilience
5. Service registry management
"""

import asyncio
import json
from typing import List, Dict, Any, Optional
from unittest.mock import AsyncMock, MagicMock

from framework.llm.retry_manager import RetryManager
from framework.llm.tool_context import ToolContext
from framework.llm.openai_utils import convert_to_openai_messages, process_tool_calls
from framework.llm.llm_service import LLMService, OpenAICompletionService
from framework.models.core_models import RetryStrategy, LLMParams
from framework.services import ServiceRegistry
from config.error_handling import ToolRetryFailedError

# Test results tracking
test_results = []


def test_passed(test_name: str, message: str = ""):
    """Record a test pass."""
    test_results.append({
        'test': test_name,
        'status': 'PASS',
        'message': message
    })
    print(f"✅ {test_name}: {message}")


def test_failed(test_name: str, error: str):
    """Record a test failure."""
    test_results.append({
        'test': test_name,
        'status': 'FAIL',
        'message': error
    })
    print(f"❌ {test_name}: {error}")


def print_section(title: str):
    """Print a formatted section header."""
    print(f"\n{'='*50}")
    print(f"🤖 {title}")
    print('='*50)


def print_results():
    """Print final test results."""
    print("\n" + "="*50)
    print("📊 LLM SERVICES TEST RESULTS")
    print("="*50)
    
    passed = sum(1 for r in test_results if r['status'] == 'PASS')
    failed = sum(1 for r in test_results if r['status'] == 'FAIL')
    total = len(test_results)
    
    print(f"✅ Passed: {passed}/{total} ({passed/total*100:.1f}%)")
    print(f"❌ Failed: {failed}/{total} ({failed/total*100:.1f}%)")
    
    if failed > 0:
        print("\nFailed Tests:")
        for result in test_results:
            if result['status'] == 'FAIL':
                print(f"  ❌ {result['test']}: {result['message']}")


async def test_retry_manager():
    """Test RetryManager functionality."""
    print_section("Retry Manager Tests")
    
    # Test 1: Basic retry configuration
    try:
        config = RetryManager.configure_retry(
            strategy=RetryStrategy.EXPONENTIAL,
            max_retries=3,
            retry_delay=0.1,
            backoff_factor=2.0
        )
        
        assert config['retry_enabled'] == True
        assert config['max_attempts'] == 4  # max_retries + 1
        assert config['strategy'] == RetryStrategy.EXPONENTIAL
        assert config['retry_delay'] == 0.1
        assert config['backoff_factor'] == 2.0
        
        test_passed("Retry configuration", "Configuration created correctly")
    except Exception as e:
        test_failed("Retry configuration", str(e))
    
    # Test 2: No retry configuration
    try:
        config = RetryManager.configure_retry(
            strategy=RetryStrategy.NONE,
            max_retries=0
        )
        
        assert config['retry_enabled'] == False
        assert config['max_attempts'] == 1
        assert config['retry_decorator'] is None
        
        test_passed("No retry configuration", "No-retry config works correctly")
    except Exception as e:
        test_failed("No retry configuration", str(e))
    
    # Test 3: Successful function execution
    try:
        config = RetryManager.configure_retry(
            strategy=RetryStrategy.FIXED,
            max_retries=2,
            retry_delay=0.01
        )
        
        async def success_function():
            return "success"
        
        result = await RetryManager.execute_with_retry(
            success_function,
            config
        )
        
        assert result == "success"
        
        test_passed("Successful execution", "Function executed without retry")
    except Exception as e:
        test_failed("Successful execution", str(e))
    
    # Test 4: Function with transient failures
    try:
        config = RetryManager.configure_retry(
            strategy=RetryStrategy.FIXED,
            max_retries=2,
            retry_delay=0.01
        )
        
        call_count = 0
        
        async def failing_function():
            nonlocal call_count
            call_count += 1
            if call_count < 2:
                raise ConnectionError("Transient network error")
            return "success_after_retry"
        
        result = await RetryManager.execute_with_retry(
            failing_function,
            config
        )
        
        assert result == "success_after_retry"
        assert call_count == 2  # Should have retried once
        
        test_passed("Retry on failure", f"Succeeded after {call_count} attempts")
    except Exception as e:
        test_failed("Retry on failure", str(e))


async def test_tool_context():
    """Test ToolContext functionality."""
    print_section("Tool Context Tests")
    
    # Test 1: Basic context creation
    try:
        context = ToolContext(
            conversation_id="conv_123",
            message_id="msg_456",
            run_id="run_789",
            agent_name="TestAgent"
        )
        
        assert context.conversation_id == "conv_123"
        assert context.message_id == "msg_456"
        assert context.run_id == "run_789"
        assert context.agent_name == "TestAgent"
        
        test_passed("Context creation", "Context created with correct values")
    except Exception as e:
        test_failed("Context creation", str(e))
    
    # Test 2: Context serialization
    try:
        context = ToolContext(
            conversation_id="conv_123",
            message_id="msg_456",
            metadata={"test_key": "test_value"}
        )
        
        # Test dict conversion
        context_dict = context.to_dict() if hasattr(context, 'to_dict') else context.__dict__
        
        assert "conversation_id" in context_dict
        assert "message_id" in context_dict
        assert context_dict.get("conversation_id") == "conv_123"
        
        test_passed("Context serialization", "Context serialized correctly")
    except Exception as e:
        test_failed("Context serialization", str(e))
    
    # Test 3: Context with LLM config override
    try:
        context = ToolContext(
            conversation_id="conv_123",
            llm_config_override={"temperature": 0.7, "model": "gpt-4"}
        )
        
        assert context.llm_config_override is not None
        assert context.llm_config_override["temperature"] == 0.7
        
        test_passed("Context with LLM config", "LLM config override handled correctly")
    except Exception as e:
        test_failed("Context with LLM config", str(e))


async def test_openai_utils():
    """Test OpenAI utilities."""
    print_section("OpenAI Utils Tests")
    
    # Test 1: Message conversion
    try:
        messages = [
            {"role": "system", "content": "You are a helpful assistant"},
            {"role": "user", "content": "Hello"},
            {"role": "assistant", "content": "Hi there!"}
        ]
        
        converted = convert_to_openai_messages(messages)
        
        assert len(converted) == 3
        assert converted[0]["role"] == "system"
        assert converted[1]["role"] == "user"
        assert converted[2]["role"] == "assistant"
        
        test_passed("Message conversion", f"Converted {len(messages)} messages")
    except Exception as e:
        test_failed("Message conversion", str(e))
    
    # Test 2: Tool call processing
    try:
        # Mock tool call structure
        tool_calls = [
            {
                "id": "call_123",
                "type": "function",
                "function": {
                    "name": "test_tool",
                    "arguments": json.dumps({"param1": "value1", "param2": 42})
                }
            }
        ]
        
        processed = process_tool_calls(tool_calls)
        
        assert len(processed) == 1
        assert processed[0]["id"] == "call_123"
        assert processed[0]["function"]["name"] == "test_tool"
        
        # Check arguments parsing
        args = json.loads(processed[0]["function"]["arguments"])
        assert args["param1"] == "value1"
        assert args["param2"] == 42
        
        test_passed("Tool call processing", f"Processed {len(tool_calls)} tool calls")
    except Exception as e:
        test_failed("Tool call processing", str(e))
    
    # Test 3: Complex message structures
    try:
        complex_messages = [
            {
                "role": "user",
                "content": "Test message with tool calls",
                "tool_calls": [
                    {
                        "id": "call_456",
                        "function": {
                            "name": "calculator",
                            "arguments": '{"operation": "add", "a": 5, "b": 3}'
                        }
                    }
                ]
            }
        ]
        
        converted = convert_to_openai_messages(complex_messages)
        
        assert len(converted) == 1
        assert converted[0]["role"] == "user"
        assert "content" in converted[0]
        
        test_passed("Complex message conversion", "Complex structures handled correctly")
    except Exception as e:
        test_failed("Complex message conversion", str(e))


async def test_llm_service():
    """Test LLMService functionality."""
    print_section("LLM Service Tests")
    
    # Test 1: LLMParams creation
    try:
        params = LLMParams.from_config(
            config={
                "model": "gpt-4",
                "temperature": 0.7,
                "max_tokens": 1000
            },
            messages=[{"role": "user", "content": "Test"}],
            stream=True
        )
        
        assert params.model == "gpt-4"
        assert params.temperature == 0.7
        assert params.max_tokens == 1000
        assert params.stream == True
        assert len(params.messages) == 1
        
        test_passed("LLMParams creation", "Parameters created correctly")
    except Exception as e:
        test_failed("LLMParams creation", str(e))
    
    # Test 2: Mock LLM service
    try:
        # Create a mock service that mimics the interface
        class MockLLMService:
            async def create_chat_completion(self, **kwargs):
                return {
                    "choices": [
                        {
                            "message": {
                                "content": "Mock response",
                                "role": "assistant"
                            }
                        }
                    ]
                }
        
        service = MockLLMService()
        
        # Test the service
        response = await service.create_chat_completion(
            messages=[{"role": "user", "content": "Test"}],
            model="gpt-4",
            temperature=0.7
        )
        
        assert "choices" in response
        assert response["choices"][0]["message"]["content"] == "Mock response"
        
        test_passed("Mock LLM service", "Service interface works correctly")
    except Exception as e:
        test_failed("Mock LLM service", str(e))


async def test_service_registry():
    """Test ServiceRegistry functionality."""
    print_section("Service Registry Tests")
    
    # Test 1: Service registration
    try:
        # Clear any existing services
        ServiceRegistry.clear()
        
        # Create mock service
        mock_service = MagicMock()
        mock_service.name = "test_service"
        
        # Register service
        ServiceRegistry.register(LLMService, mock_service)
        
        # Retrieve service
        retrieved = ServiceRegistry.get(LLMService)
        
        assert retrieved is not None
        assert retrieved.name == "test_service"
        
        test_passed("Service registration", "Service registered and retrieved")
    except Exception as e:
        test_failed("Service registration", str(e))
    
    # Test 2: Service existence check
    try:
        # Should exist from previous test
        exists = ServiceRegistry.exists(LLMService)
        assert exists == True
        
        # Should not exist
        class NonExistentService:
            pass
        
        not_exists = ServiceRegistry.exists(NonExistentService)
        assert not_exists == False
        
        test_passed("Service existence check", "Existence checks work correctly")
    except Exception as e:
        test_failed("Service existence check", str(e))
    
    # Test 3: Service clearing
    try:
        ServiceRegistry.clear()
        
        # Should no longer exist
        exists = ServiceRegistry.exists(LLMService)
        assert exists == False
        
        test_passed("Service clearing", "Services cleared correctly")
    except Exception as e:
        test_failed("Service clearing", str(e))


async def test_error_handling():
    """Test error handling and resilience."""
    print_section("Error Handling Tests")
    
    # Test 1: Retry failure handling
    try:
        config = RetryManager.configure_retry(
            strategy=RetryStrategy.FIXED,
            max_retries=2,
            retry_delay=0.01
        )
        
        async def always_failing_function():
            raise ValueError("This function always fails")
        
        try:
            await RetryManager.execute_with_retry(
                always_failing_function,
                config
            )
            # Should not reach here
            test_failed("Retry failure handling", "Should have raised ToolRetryFailedError")
        except ToolRetryFailedError as e:
            assert "This function always fails" in str(e)
            test_passed("Retry failure handling", "ToolRetryFailedError raised correctly")
        except Exception as e:
            test_failed("Retry failure handling", f"Unexpected error: {e}")
    
    except Exception as e:
        test_failed("Retry failure handling", str(e))
    
    # Test 2: Configuration validation
    try:
        # Test invalid configuration
        try:
            RetryManager.configure_retry(
                strategy=RetryStrategy.EXPONENTIAL,
                max_retries=None  # Invalid: None when retry enabled
            )
            test_failed("Configuration validation", "Should have raised ValueError")
        except ValueError as e:
            assert "max_retries cannot be None" in str(e)
            test_passed("Configuration validation", "Invalid config rejected correctly")
    
    except Exception as e:
        test_failed("Configuration validation", str(e))
    
    # Test 3: Service error handling
    try:
        # Test service that doesn't exist
        retrieved = ServiceRegistry.get(LLMService)
        assert retrieved is None  # Should return None, not raise
        
        test_passed("Service error handling", "Missing service handled gracefully")
    except Exception as e:
        test_failed("Service error handling", str(e))


async def test_integration_scenarios():
    """Test integration scenarios."""
    print_section("Integration Scenarios Tests")
    
    # Test 1: Complete LLM service flow
    try:
        # Clear registry
        ServiceRegistry.clear()
        
        # Create mock OpenAI service
        mock_openai = AsyncMock()
        mock_openai.create_chat_completion = AsyncMock(return_value={
            "choices": [{"message": {"content": "Integration test response"}}]
        })
        
        # Create completion service
        completion_service = OpenAICompletionService(mock_openai)
        
        # Register service
        ServiceRegistry.register(LLMService, completion_service)
        
        # Test service usage
        service = ServiceRegistry.get(LLMService)
        response = await service.create_chat_completion(
            messages=[{"role": "user", "content": "Test"}],
            model="gpt-4",
            temperature=0.7
        )
        
        assert "choices" in response
        assert response["choices"][0]["message"]["content"] == "Integration test response"
        
        test_passed("Complete LLM flow", "End-to-end flow works correctly")
    except Exception as e:
        test_failed("Complete LLM flow", str(e))
    
    # Test 2: Retry with tool context
    try:
        config = RetryManager.configure_retry(
            strategy=RetryStrategy.FIXED,
            max_retries=1,
            retry_delay=0.01
        )
        
        context = ToolContext(
            conversation_id="test_conv",
            agent_name="TestAgent"
        )
        
        attempt_count = 0
        
        async def context_function():
            nonlocal attempt_count
            attempt_count += 1
            if attempt_count == 1:
                raise ConnectionError("Network error")
            return f"Success with context: {context.agent_name}"
        
        result = await RetryManager.execute_with_retry(
            context_function,
            config
        )
        
        assert "Success with context: TestAgent" in result
        assert attempt_count == 2
        
        test_passed("Retry with context", "Context preserved through retries")
    except Exception as e:
        test_failed("Retry with context", str(e))


async def main():
    """Run all LLM service tests."""
    print("🚀 Starting LLM Services Tests")
    print("="*50)
    
    try:
        # Run all test categories
        await test_retry_manager()
        await test_tool_context()
        await test_openai_utils()
        await test_llm_service()
        await test_service_registry()
        await test_error_handling()
        await test_integration_scenarios()
        
    except Exception as e:
        print(f"❌ Test suite failed: {e}")
        test_failed("Test suite execution", str(e))
    
    # Print final results
    print_results()
    
    # Return success/failure
    failed_count = sum(1 for r in test_results if r['status'] == 'FAIL')
    return failed_count == 0


if __name__ == "__main__":
    success = asyncio.run(main())
    exit(0 if success else 1) 