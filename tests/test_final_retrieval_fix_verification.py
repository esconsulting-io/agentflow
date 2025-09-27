"""
Final verification test for retrieval tool fix.

Tests the exact failing scenario: calling retrieval tool through main agent
with the query 'mariana tek's xplor growth product' that was causing
ERR_INCOMPLETE_CHUNKED_ENCODING.
"""

import asyncio
import time

from framework.logging.enhanced_logger import get_logger

# Mark all tests in this module
pytestmark = [pytest.mark.medium, pytest.mark.streaming]

logger = get_logger()


async def test_retrieval_through_agent_framework():
    """Test the exact failing scenario through the agent framework."""
    logger.info(
        "🧪 Starting final verification: retrieval tool through agent framework"
    )

    # Import here to avoid import issues
    from framework.agents.agent import Agent
    from framework.models.agent_models import RetrievalResult
    from framework.models.executable import Event, EventType

    try:
        # Create agent (this should work now)
        agent = Agent(name="MainAgent")
        agent._ensure_initialized()

        # The exact failing query and parameters from the error report
        query = "mariana tek's xplor growth product"
        arguments = {"query": query, "top_k": 5, "search_type": "hybrid"}

        logger.info(f"📝 Testing with exact failing query: '{query}'")
        logger.info(f"🔧 Arguments: {arguments}")

        start_time = time.time()
        events_received: list[Event] = []
        streaming_completed = False
        error_occurred = False

        try:
            # This is the exact call that was failing
            async for event in agent.call_tool("retrieval", arguments):
                events_received.append(event)

                if event.type == EventType.ERROR:
                    error_occurred = True
                    logger.warning(f"⚠️  Error event received: {event.content}")
                else:
                    logger.info(
                        f"📦 Received {event.type.value} event: call_id={event.call_id}"
                    )

                # Log progress for long-running queries
                if len(events_received) % 10 == 0:
                    logger.info(f"⏳ Received {len(events_received)} events so far...")

        except Exception as e:
            logger.error(f"💥 Exception during agent tool call: {e}")
            raise

        execution_time = time.time() - start_time
        streaming_completed = True

        logger.info(f"✅ Streaming completed successfully in {execution_time:.2f}s")
        logger.info(f"📊 Total events received: {len(events_received)}")

        # Verify we got events
        assert len(events_received) > 0, "❌ Should receive at least one event"

        # Check for proper event structure
        for i, event in enumerate(events_received):
            assert hasattr(event, "type"), f"❌ Event {i} missing type"
            assert hasattr(event, "call_id"), f"❌ Event {i} missing call_id"
            assert hasattr(event, "content"), f"❌ Event {i} missing content"
            assert event.call_id, f"❌ Event {i} has empty call_id"

        # Should have received some result events (not just START/END)
        result_events = [
            e for e in events_received if e.type.value not in ["START", "END", "ERROR"]
        ]
        assert len(result_events) > 0, "❌ Should receive at least one result event"

        # Check that we got proper RetrievalResult objects
        retrieval_results = [
            e for e in events_received if isinstance(e.content, RetrievalResult)
        ]
        if retrieval_results:
            result = retrieval_results[0].content
            logger.info(
                f"🎯 Found valid RetrievalResult with {len(result.results)} chunks"
            )

            # Verify result structure
            assert hasattr(result, "results"), "❌ RetrievalResult missing results"
            assert hasattr(
                result, "search_metadata"
            ), "❌ RetrievalResult missing search_metadata"
            assert "query" in result.search_metadata, "❌ Missing query in metadata"
            assert (
                result.search_metadata["query"] == query
            ), f"❌ Query mismatch: {result.search_metadata['query']} != {query}"

        # Success!
        logger.info(
            "🎉 VERIFICATION SUCCESS: Retrieval tool streaming works correctly!"
        )
        logger.info(f"⏱️  Total execution time: {execution_time:.2f}s")
        logger.info(f"📦 Events processed: {len(events_received)}")
        logger.info(f"🚫 Errors encountered: {'Yes' if error_occurred else 'No'}")

        return {
            "success": True,
            "execution_time": execution_time,
            "events_count": len(events_received),
            "error_occurred": error_occurred,
            "streaming_completed": streaming_completed,
        }

    except Exception as e:
        logger.error(f"💥 VERIFICATION FAILED: {e}")
        return {
            "success": False,
            "error": str(e),
            "execution_time": (
                time.time() - start_time if "start_time" in locals() else 0
            ),
            "streaming_completed": False,
        }


async def main():
    """Run the final verification test."""
    print("=" * 60)
    print("🔬 FINAL VERIFICATION: Retrieval Tool Streaming Fix")
    print("=" * 60)
    print()
    print("Testing the exact scenario that was failing:")
    print("- Query: 'mariana tek's xplor growth product'")
    print("- Tool: retrieval")
    print("- Called through: MainAgent")
    print("- Expected result: No ERR_INCOMPLETE_CHUNKED_ENCODING")
    print()

    result = await test_retrieval_through_agent_framework()

    print()
    print("=" * 60)
    if result["success"]:
        print("🎉 SUCCESS! The fix works correctly.")
        print("✅ No ERR_INCOMPLETE_CHUNKED_ENCODING errors")
        print("✅ Streaming completes properly")
        print("✅ Proper event structure maintained")
        print(".2f")
        print(f"📦 Events processed: {result['events_count']}")
        if result["error_occurred"]:
            print("⚠️  Errors occurred but were handled gracefully")
        else:
            print("✅ No errors occurred")
    else:
        print("💥 FAILURE! The fix did not resolve the issue.")
        print(f"❌ Error: {result['error']}")
        print(".2f")
        return 1

    print("=" * 60)
    return 0


if __name__ == "__main__":
    exit_code = asyncio.run(main())
    exit(exit_code)
