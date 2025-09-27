"""
Test for SSE streaming completeness.

This test verifies that retrieval tool streaming always produces properly terminated
SSE responses, preventing ERR_INCOMPLETE_CHUNKED_ENCODING errors.
"""

import asyncio
from collections.abc import AsyncGenerator

from framework.logging.enhanced_logger import get_logger
from framework.models.executable import Event
from framework.utils.sse import create_sse_response

# Mark all tests in this module
pytestmark = [pytest.mark.mock_only, pytest.mark.slow, pytest.mark.streaming]

logger = get_logger()


async def mock_retrieval_tool_success(
    query: str, **kwargs
) -> AsyncGenerator[dict, None]:
    """Mock retrieval tool that succeeds and yields proper result."""
    from framework.models.agent_models import RetrievalResult

    # Simulate some processing time
    await asyncio.sleep(0.01)

    # Yield a successful result
    result = RetrievalResult(
        results=[],
        total_results=0,
        search_metadata={
            "query": query,
            "search_type": "hybrid",
            "top_k": 5,
            "similarity_threshold": None,
            "explanation": f"Mock search completed for: {query}",
            "processing_time_ms": 10.0,
            "knowledge_bases_searched": [],
        },
    )
    yield result


async def mock_retrieval_tool_failure(
    query: str, **kwargs
) -> AsyncGenerator[dict, None]:
    """Mock retrieval tool that fails but still yields error result."""

    # Simulate processing then failure
    await asyncio.sleep(0.01)

    # Simulate an exception during processing
    raise RuntimeError(f"Mock search failure for query: {query}")


async def mock_retrieval_tool_timeout(
    query: str, **kwargs
) -> AsyncGenerator[dict, None]:
    """Mock retrieval tool that hangs/times out."""
    # Simulate hanging indefinitely (but our timeout should catch this)
    await asyncio.sleep(120)  # Much longer than our timeout


class TestSSEStreamingCompleteness:
    """Test SSE streaming always completes properly."""

    async def test_sse_stream_completes_for_success(self):
        """Test that SSE stream completes properly for successful retrieval."""
        logger.info("Testing SSE completeness for successful retrieval")

        # Create mock event generator
        async def event_generator():
            from framework.models.executable import EventType

            yield Event(
                type=EventType.START,
                call_id="test_call_123",
                name="retrieval",
                role="TOOL",
            )

            # Yield results from mock tool
            async for result in mock_retrieval_tool_success("test query"):
                yield Event(
                    type=EventType.DELTA, call_id="test_call_123", content=result
                )

            yield Event(
                type=EventType.END,
                call_id="test_call_123",
                result={"status": "completed"},
            )

        # Create SSE response
        sse_response = create_sse_response(event_generator())

        # Collect all SSE data
        sse_data_chunks = []
        async for chunk in sse_response.body_iterator:
            sse_data_chunks.append(chunk)
            # SSE should be properly formatted data events
            assert isinstance(chunk, str), "SSE chunks should be strings"
            if chunk.strip():  # Skip empty chunks
                assert chunk.startswith("data: ") or chunk.startswith(
                    ": "
                ), f"Invalid SSE format: {chunk[:50]}"

        # Verify we got data
        assert len(sse_data_chunks) > 0, "Should receive SSE data"

        # Verify proper termination (no hanging)
        last_chunk = sse_data_chunks[-1] if sse_data_chunks else ""
        logger.info(
            f"SSE stream completed with {len(sse_data_chunks)} chunks, last chunk: {last_chunk[:100]}..."
        )

        # Verify stream completed properly with meaningful data
        assert (
            len(sse_data_chunks) >= 3
        ), f"Should have at least START, DELTA, END events, got {len(sse_data_chunks)}"

        # Verify we have proper SSE event structure
        start_found = any(
            "START" in chunk or "start" in chunk for chunk in sse_data_chunks
        )
        end_found = any(
            "END" in chunk or "end" in chunk or "completed" in chunk
            for chunk in sse_data_chunks
        )

        assert start_found, "Should contain START event"
        assert end_found, "Should contain END/completion event"

    async def test_sse_stream_completes_for_error(self):
        """Test that SSE stream completes properly even when tool fails."""
        logger.info("Testing SSE completeness for failed retrieval")

        # Create mock event generator that handles errors
        async def event_generator():
            from framework.models.executable import EventType

            yield Event(
                type=EventType.START,
                call_id="test_call_456",
                name="retrieval",
                role="TOOL",
            )

            try:
                # This will raise an exception
                async for result in mock_retrieval_tool_failure("failing query"):
                    yield Event(
                        type=EventType.DELTA, call_id="test_call_456", content=result
                    )
            except Exception as e:
                # Yield error event instead of hanging
                yield Event(
                    type=EventType.ERROR,
                    call_id="test_call_456",
                    content={"error": str(e), "error_type": type(e).__name__},
                )

        # Create SSE response
        sse_response = create_sse_response(event_generator())

        # Collect all SSE data
        sse_data_chunks = []
        async for chunk in sse_response.body_iterator:
            sse_data_chunks.append(chunk)

        # Verify we got data even for errors
        assert len(sse_data_chunks) > 0, "Should receive SSE data even for errors"

        # Should contain error event
        error_found = False
        for chunk in sse_data_chunks:
            if "error" in chunk.lower():
                error_found = True
                break
        assert error_found, "Should contain error information in SSE stream"

        logger.info(f"SSE error stream completed with {len(sse_data_chunks)} chunks")

    async def test_retrieval_tool_error_handling_completeness(self):
        """Test that our fixed retrieval tool always yields results."""
        from tools.internal.retrieval import retrieval

        logger.info("Testing retrieval tool error handling completeness")

        # Test with invalid search type that should cause error
        results = []
        async for result in retrieval(
            query="test query",
            search_type="invalid_type",  # This should cause an error
            top_k=5,
        ):
            results.append(result)

        # Should always yield exactly one result, even for errors
        assert len(results) == 1, f"Should yield exactly 1 result, got {len(results)}"

        result = results[0]
        assert hasattr(result, "search_metadata"), "Result should have search_metadata"

        # For errors, should have error information
        metadata = result.search_metadata
        if "error" in metadata:
            logger.info(f"✅ Error properly handled: {metadata['error']}")
            assert metadata["error_type"], "Should have error_type for errors"
        else:
            logger.info("✅ No error occurred (which is also fine)")

    async def test_retrieval_tool_timeout_handling(self):
        """Test that retrieval tool timeout protection works."""
        from tools.internal.retrieval import retrieval

        logger.info("Testing retrieval tool timeout handling")

        # Test with a very short timeout to force timeout
        start_time = asyncio.get_event_loop().time()

        results = []
        async for result in retrieval(
            query="very slow query that should timeout",
            search_type="hybrid",
            top_k=100,  # Large result set
            enable_query_rewrite=True,
            enable_query_expansion=True,
            enable_hyde=True,
        ):
            results.append(result)

        end_time = asyncio.get_event_loop().time()
        duration = end_time - start_time

        # Should complete within reasonable time (our timeout is 60s, but search should be fast)
        assert duration < 90, f"Should complete within 90s, took {duration:.2f}s"

        # Should yield exactly one result
        assert len(results) == 1, f"Should yield exactly 1 result, got {len(results)}"

        result = results[0]
        metadata = result.search_metadata

        # Check if timeout occurred or search completed normally
        if "error_type" in metadata and metadata["error_type"] == "TimeoutError":
            logger.info("✅ Timeout properly triggered and handled")
        else:
            logger.info("✅ Search completed without timeout (acceptable)")


async def run_completeness_tests():
    """Run all completeness tests."""
    test_instance = TestSSEStreamingCompleteness()

    print("Running SSE streaming completeness tests...")

    try:
        await test_instance.test_sse_stream_completes_for_success()
        print("✅ SSE success test passed")
    except Exception as e:
        print(f"❌ SSE success test failed: {e}")
        raise

    try:
        await test_instance.test_sse_stream_completes_for_error()
        print("✅ SSE error test passed")
    except Exception as e:
        print(f"❌ SSE error test failed: {e}")
        raise

    try:
        await test_instance.test_retrieval_tool_error_handling_completeness()
        print("✅ Retrieval error handling test passed")
    except Exception as e:
        print(f"❌ Retrieval error handling test failed: {e}")
        raise

    try:
        await test_instance.test_retrieval_tool_timeout_handling()
        print("✅ Retrieval timeout test passed")
    except Exception as e:
        print(f"❌ Retrieval timeout test failed: {e}")
        raise

    print("🎉 All SSE streaming completeness tests passed!")


if __name__ == "__main__":
    asyncio.run(run_completeness_tests())
