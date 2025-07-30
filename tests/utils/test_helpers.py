"""
Test helper functions and utilities.

This module provides utility functions that make testing easier
and more consistent across the test suite.
"""

import asyncio
from typing import List, Dict, Any, Optional, Callable, Awaitable
from .unified_test_utils import TestServiceFactory
from .test_assertions import TestAssertions


async def quick_agent_test(agent_config=None, message="Test message", expected_chunk_types=None):
    """
    Quick test utility for basic agent functionality.
    
    Args:
        agent_config: Optional agent configuration
        message: Message to send to agent
        expected_chunk_types: List of expected chunk types
        
    Returns:
        List of chunks received from agent
    """
    # Set up test environment
    TestServiceFactory.setup_test_environment()
    
    # Create test agent
    if agent_config is None:
        agent_config = {"name": "QuickTestAgent"}
    
    agent = TestServiceFactory.create_test_agent(**agent_config)
    
    # Collect chunks
    chunks = []
    async def chunk_collector(chunk):
        # Handle both UniversalStageChunk objects and dictionaries
        if hasattr(chunk, 'model_dump'):
            # It's a Pydantic model
            chunk_dict = chunk.model_dump()
        elif hasattr(chunk, '__dict__'):
            # It's an object with attributes
            chunk_dict = chunk.__dict__
        else:
            # It's already a dictionary
            chunk_dict = chunk
        chunks.append(chunk_dict)
    
    # Run agent
    async for chunk in agent.run(message, stream=True, verbose=True):
        await chunk_collector(chunk)
    
    # Assert expected chunk types if provided
    if expected_chunk_types:
        TestAssertions.assert_chunks_received(chunks, expected_chunk_types)
    
    return chunks


async def capability_test(capabilities=None, expected_tools=None):
    """
    Test agent capabilities and tool usage.
    
    Args:
        capabilities: List of capabilities to enable
        expected_tools: List of tools expected to be called
        
    Returns:
        List of chunks received from agent
    """
    if capabilities is None:
        capabilities = ["planning"]
    
    # Set up test environment
    TestServiceFactory.setup_test_environment()
    
    # Create agent with capabilities
    agent_config = {
        "name": "CapabilityTestAgent",
        **{f"enable_{cap}": True for cap in capabilities}
    }
    
    agent = TestServiceFactory.create_test_agent(**agent_config)
    
    # Collect chunks
    chunks = []
    async def chunk_collector(chunk):
        # Handle both UniversalStageChunk objects and dictionaries
        if hasattr(chunk, 'model_dump'):
            chunk_dict = chunk.model_dump()
        elif hasattr(chunk, '__dict__'):
            chunk_dict = chunk.__dict__
        else:
            chunk_dict = chunk
        chunks.append(chunk_dict)
    
    # Run agent with a message that should trigger capabilities
    message = "Please help me plan a complex task with multiple steps."
    async for chunk in agent.run(message, stream=True, verbose=True):
        await chunk_collector(chunk)
    
    # Assert expected tools were called if provided
    if expected_tools:
        TestAssertions.assert_tools_called(chunks, expected_tools)
    
    return chunks


def create_test_conversation_history(messages: List[Dict[str, str]]) -> List[Dict[str, str]]:
    """
    Create a test conversation history.
    
    Args:
        messages: List of message dictionaries with 'role' and 'content'
        
    Returns:
        Formatted conversation history
    """
    return [{"role": msg["role"], "content": msg["content"]} for msg in messages]


async def run_agent_with_timeout(agent, message: str, timeout: float = 30.0) -> List[Dict]:
    """
    Run an agent with a timeout to prevent hanging tests.
    
    Args:
        agent: Agent instance to run
        message: Message to send to agent
        timeout: Timeout in seconds
        
    Returns:
        List of chunks received from agent
        
    Raises:
        asyncio.TimeoutError: If agent doesn't complete within timeout
    """
    chunks = []
    
    async def collect_chunks():
        async for chunk in agent.run(message, stream=True, verbose=True):
            if hasattr(chunk, 'model_dump'):
                chunk_dict = chunk.model_dump()
            elif hasattr(chunk, '__dict__'):
                chunk_dict = chunk.__dict__
            else:
                chunk_dict = chunk
            chunks.append(chunk_dict)
    
    await asyncio.wait_for(collect_chunks(), timeout=timeout)
    return chunks


def assert_no_errors_in_chunks(chunks: List[Dict]):
    """
    Assert that no error chunks are present in the chunk list.
    
    Args:
        chunks: List of chunk dictionaries
        
    Raises:
        AssertionError: If any error chunks are found
    """
    error_chunks = [c for c in chunks if c.get('type') == 'error']
    if error_chunks:
        error_messages = [c.get('content', 'Unknown error') for c in error_chunks]
        raise AssertionError(f"Found error chunks: {error_messages}")


def extract_final_result(chunks: List[Dict]) -> Any:
    """
    Extract the final result from a list of chunks.
    
    Args:
        chunks: List of chunk dictionaries
        
    Returns:
        The final result content
        
    Raises:
        ValueError: If no final result is found
    """
    end_chunks = [c for c in chunks if c.get('type') == 'end']
    if not end_chunks:
        raise ValueError("No end chunks found")
    
    final_chunk = end_chunks[-1]
    if 'result' not in final_chunk:
        raise ValueError("No result found in final chunk")
    
    return final_chunk['result'] 