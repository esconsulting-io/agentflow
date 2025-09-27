"""
Test for retrieval tool streaming fix.

This test reproduces the ERR_INCOMPLETE_CHUNKED_ENCODING issue and verifies
that the fix ensures proper streaming termination.
"""

import asyncio
import time

import pytest

# Mark all tests in this module
pytestmark = [pytest.mark.slow, pytest.mark.streaming]

from framework.agents.agent import Agent
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import RetrievalResult

logger = get_logger()


class TestRetrievalStreamingFix:
    """Test cases for retrieval tool streaming behavior."""

    @pytest.mark.asyncio
    async def test_retrieval_tool_streams_properly_direct_call(self):
        """Test that retrieval tool streaming completes properly with direct call."""
        # Import the retrieval tool directly
        from tools.internal.retrieval import retrieval

        # Test query that was failing
        query = "mariana tek's xplor growth product"

        logger.info(f"Testing retrieval tool streaming with query: {query}")

        # Call the retrieval tool directly
        start_time = time.time()
        results_received = []
        error_occurred = False

        try:
            async for result in retrieval(query=query, top_k=5, search_type="hybrid"):
                results_received.append(result)
                logger.info(f"Received result: {type(result)}")

                # Check that we get proper RetrievalResult
                assert isinstance(
                    result, RetrievalResult
                ), f"Expected RetrievalResult, got {type(result)}"
                assert hasattr(result, "results"), "RetrievalResult should have results"
                assert hasattr(
                    result, "search_metadata"
                ), "RetrievalResult should have search_metadata"

        except Exception as e:
            error_occurred = True
            logger.error(f"Exception during streaming: {e}")
            raise  # Re-raise to fail test

        execution_time = time.time() - start_time
        logger.info(
            f"Streaming completed in {execution_time:.2f}s, received {len(results_received)} results"
        )

        # Verify we received exactly one result (retrieval yields single result)
        assert (
            len(results_received) == 1
        ), f"Should receive exactly 1 result, got {len(results_received)}"

        # Verify the result has proper structure
        result = results_received[0]
        assert hasattr(result, "results"), "Result should have results"
        assert hasattr(result, "search_metadata"), "Result should have search_metadata"

        # Check that search_metadata has required fields
        metadata = result.search_metadata
        assert "query" in metadata, "Should have query in metadata"
        assert (
            metadata["query"] == query
        ), f"Query should match: {metadata['query']} != {query}"

        logger.info(
            f"✅ Direct retrieval tool streaming test passed - found {len(result.results)} results"
        )

    @pytest.mark.asyncio
    async def test_retrieval_tool_error_handling(self):
        """Test that retrieval tool handles errors gracefully without hanging streams."""
        agent = Agent(name="TestAgent")
        await agent._ensure_initialized()

        # Test with invalid parameters that should trigger an error
        arguments = {
            "query": "",  # Empty query should cause an error
            "top_k": 5,
            "search_type": "invalid_search_type",  # Invalid search type
        }

        logger.info("Testing retrieval tool error handling")

        events_received = []
        error_events = []

        try:
            async for event in agent.call_tool("retrieval", arguments):
                events_received.append(event)
                logger.info(f"Received event: {event.type.value}")

                if event.type.value == "ERROR":
                    error_events.append(event)
                    logger.info(f"Error event: {event.content}")

        except Exception as e:
            logger.error(f"Unexpected exception during error test: {e}")
            pytest.fail(f"Error handling failed with exception: {e}")

        # Verify we received events even during error
        assert len(events_received) > 0, "Should receive events even during error"

        # Should have received some result/error events (not hang)
        result_events = [
            e for e in events_received if e.type.value not in ["START", "END"]
        ]
        assert len(result_events) > 0, "Should receive result events even for errors"

        logger.info("✅ Retrieval tool error handling test passed")

    @pytest.mark.asyncio
    async def test_retrieval_tool_timeout_protection(self):
        """Test that retrieval tool timeout protection works."""
        agent = Agent(name="TestAgent")
        await agent._ensure_initialized()

        # Test with a query that might be slow but should timeout properly
        arguments = {
            "query": "very complex query that might be slow but should timeout gracefully",
            "top_k": 100,  # Large result set
            "search_type": "hybrid",
            "enable_query_rewrite": True,
            "enable_query_expansion": True,
            "enable_hyde": True,
        }

        logger.info("Testing retrieval tool timeout protection")

        start_time = time.time()
        events_received = []
        timeout_detected = False

        try:
            async for event in agent.call_tool("retrieval", arguments):
                events_received.append(event)

                # Check if we got a timeout error
                if (
                    event.type.value == "DELTA"
                    and isinstance(event.content, RetrievalResult)
                    and event.content.search_metadata.get("error_type")
                    == "TimeoutError"
                ):
                    timeout_detected = True
                    logger.info("Timeout error properly handled")

        except Exception as e:
            logger.error(f"Exception during timeout test: {e}")
            # This is acceptable - timeout might manifest as exception

        execution_time = time.time() - start_time
        logger.info(f"Timeout test completed in {execution_time:.2f}s")

        # Should not hang indefinitely (60 second timeout in code)
        assert (
            execution_time < 120
        ), f"Test should not hang, completed in {execution_time:.2f}s"

        # Should have received some events
        assert len(events_received) > 0, "Should receive events"

        if timeout_detected:
            logger.info("✅ Timeout properly detected and handled")
        else:
            logger.info("✅ No timeout occurred (which is also acceptable)")


if __name__ == "__main__":
    # Run the tests directly for debugging
    async def run_tests():
        test_instance = TestRetrievalStreamingFix()

        print("Running retrieval streaming fix tests...")

        try:
            await test_instance.test_retrieval_tool_streams_properly_direct_call()
            print("✅ Direct streaming test passed")
        except Exception as e:
            print(f"❌ Direct streaming test failed: {e}")

        try:
            await test_instance.test_retrieval_tool_error_handling()
            print("✅ Error handling test passed")
        except Exception as e:
            print(f"❌ Error handling test failed: {e}")

        try:
            await test_instance.test_retrieval_tool_timeout_protection()
            print("✅ Timeout test passed")
        except Exception as e:
            print(f"❌ Timeout test failed: {e}")

    asyncio.run(run_tests())
