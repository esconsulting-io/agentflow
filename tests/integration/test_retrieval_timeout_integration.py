"""
Integration tests for retrieval timeout handling.

These tests ensure that the timeout management system works correctly
in the retrieval tool, including proper import handling and error recovery.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# Mark all tests in this module
pytestmark = [
    pytest.mark.flaky,
    pytest.mark.integration,
    pytest.mark.mock_only,
    pytest.mark.slow,
    pytest.mark.streaming,
]

from framework.knowledge.internals.timeout_utils import TimeoutCategory, timeout_manager
from framework.models.agent_models import RetrievalResult


class TestRetrievalTimeoutIntegration:
    """Integration tests for retrieval timeout handling."""

    async def test_timeout_manager_integration_with_retrieval(self):
        """Test that timeout manager integrates correctly with retrieval tool."""

        # Verify timeout manager is accessible and configured
        assert timeout_manager.config
        assert hasattr(timeout_manager.config, "get_timeout")

        # Test that we can get timeout values for retrieval operations
        search_timeout = timeout_manager.config.get_timeout(
            TimeoutCategory.SEARCH, "retrieval_tool_search"
        )
        assert isinstance(search_timeout, (int, float))
        assert search_timeout > 0

        print(f"Search timeout configured: {search_timeout}s")

    async def test_retrieval_timeout_error_handling(self):
        """Test that retrieval handles timeout errors gracefully with proper imports."""
        from tools.internal.retrieval import retrieval

        # Mock a scenario where search times out
        with (
            patch("framework.knowledge.knowledge_base.KnowledgeBase.list") as mock_list,
            patch(
                "framework.knowledge.internals.timeout_utils.timeout_manager.execute_with_timeout"
            ) as mock_execute,
        ):
            # Setup mock KBs
            mock_kb = MagicMock()
            mock_kb.id = "test_kb"
            mock_kb.name = "Test KB"
            mock_list.return_value = [mock_kb]

            # Mock timeout exception
            mock_execute.side_effect = asyncio.TimeoutError("Search timed out")

            # Call retrieval - should handle timeout gracefully
            results = []
            async for result in retrieval(
                query="test query that times out", top_k=5, search_type="hybrid"
            ):
                results.append(result)

            # Should get exactly one result (error result)
            assert len(results) == 1
            result = results[0]

            # Should be a RetrievalResult with error information
            assert isinstance(result, RetrievalResult)
            assert len(result.results) == 0  # No successful results
            assert "error" in result.search_metadata
            assert "TimeoutError" in result.search_metadata.get("error_type", "")

            print("✅ Timeout error handled gracefully")

    async def test_retrieval_with_forced_timeout_scenario(self):
        """Test retrieval with a scenario that forces timeout handling code path."""
        from tools.internal.retrieval import retrieval

        # Create a mock KB that will timeout
        with (
            patch("framework.knowledge.knowledge_base.KnowledgeBase.list") as mock_list,
            patch("asyncio.wait_for") as mock_wait_for,
        ):
            # Setup mock KB
            mock_kb = MagicMock()
            mock_kb.id = "test_kb"
            mock_kb.name = "Test KB"
            mock_kb.search = AsyncMock()
            mock_list.return_value = [mock_kb]

            # Mock wait_for to raise TimeoutError (simulating KB search timeout)
            mock_wait_for.side_effect = asyncio.TimeoutError("KB search timeout")

            # Call retrieval
            results = []
            async for result in retrieval(
                query="test query", top_k=1, search_type="hybrid"
            ):
                results.append(result)

            # Verify we got a result (even if error)
            assert len(results) == 1
            result = results[0]

            assert isinstance(result, RetrievalResult)
            # Should have error metadata about the timeout
            metadata = result.search_metadata
            assert "errors" in metadata
            assert len(metadata["errors"]) > 0

            # Check that the error is recorded
            errors = metadata["errors"]
            assert any("timeout" in error.get("error", "").lower() for error in errors)

            print("✅ Forced timeout scenario handled correctly")

    async def test_retrieval_successful_operation_with_timeout_manager(self):
        """Test successful retrieval operation that uses timeout manager."""
        from tools.internal.retrieval import retrieval

        # Mock successful search operation
        with (
            patch("framework.knowledge.knowledge_base.KnowledgeBase.list") as mock_list,
            patch(
                "framework.knowledge.internals.timeout_utils.timeout_manager.execute_with_timeout"
            ) as mock_execute,
        ):
            # Setup mock KB
            mock_kb = MagicMock()
            mock_kb.id = "test_kb"
            mock_kb.name = "Test KB"
            mock_list.return_value = [mock_kb]

            # Mock successful execution with empty results (simulates no matches)
            mock_execute.return_value = {
                "results": [],
                "total_results": 0,
                "search_metadata": {
                    "query": "test query",
                    "search_type": "hybrid",
                    "top_k": 5,
                    "processing_time_ms": 100.0,
                    "knowledge_bases_searched": ["test_kb"],
                    "errors": [],
                    "kb_timings": [
                        {"kb_name": "test_kb", "duration_ms": 50.0, "result_count": 0}
                    ],
                },
            }

            # Call retrieval
            results = []
            async for result in retrieval(
                query="test query", top_k=5, search_type="hybrid"
            ):
                results.append(result)

            # Verify successful operation
            assert len(results) == 1
            result = results[0]

            assert isinstance(result, RetrievalResult)
            assert len(result.results) == 0  # No matches, but successful
            assert result.search_metadata["query"] == "test query"
            assert "test_kb" in result.search_metadata["knowledge_bases_searched"]

            print("✅ Successful retrieval with timeout manager integration")

    async def test_retrieval_import_error_prevention(self):
        """Test that the import fix prevents ModuleNotFoundError during execution."""
        # This test verifies that the specific import error from the bug report is fixed

        # First, verify the correct module can be imported
        try:
            from framework.knowledge.internals.timeout_utils import (
                TimeoutCategory,
                timeout_manager,
            )

            # Should succeed
            assert TimeoutCategory.SEARCH
            assert timeout_manager
        except ImportError as e:
            pytest.fail(f"Should be able to import timeout_utils: {e}")

        # Verify the old/incorrect path fails
        with pytest.raises((ImportError, ModuleNotFoundError)):
            from framework.knowledge.utils.timeout_utils import (
                TimeoutCategory,
                timeout_manager,
            )

        print("✅ Import error prevention verified")

    async def test_retrieval_with_kb_search_timeout_simulation(self):
        """Test retrieval when individual KB searches timeout."""
        from tools.internal.retrieval import retrieval

        # Mock scenario with multiple KBs where some timeout
        with patch(
            "framework.knowledge.knowledge_base.KnowledgeBase.list"
        ) as mock_list:
            # Create mock KBs
            kb1 = MagicMock()
            kb1.id = "kb1"
            kb1.name = "KB 1"
            kb1.search = AsyncMock(return_value=[])  # Success

            kb2 = MagicMock()
            kb2.id = "kb2"
            kb2.name = "KB 2"
            kb2.search = AsyncMock(
                side_effect=asyncio.TimeoutError("Timeout")
            )  # Timeout

            mock_list.return_value = [kb1, kb2]

            # Call retrieval
            results = []
            async for result in retrieval(
                query="test query", top_k=5, search_type="hybrid"
            ):
                results.append(result)

            # Should get one result
            assert len(results) == 1
            result = results[0]

            assert isinstance(result, RetrievalResult)

            # Should have recorded the timeout error
            metadata = result.search_metadata
            assert "errors" in metadata
            errors = metadata["errors"]

            # Should have at least one error for the timeout
            timeout_errors = [
                e for e in errors if "timeout" in e.get("error", "").lower()
            ]
            assert len(timeout_errors) > 0

            print("✅ KB-level timeout handling verified")


if __name__ == "__main__":
    # Run integration tests manually
    async def run_tests():
        test_instance = TestRetrievalTimeoutIntegration()

        print("Running retrieval timeout integration tests...")

        tests = [
            test_instance.test_timeout_manager_integration_with_retrieval(),
            test_instance.test_retrieval_timeout_error_handling(),
            test_instance.test_retrieval_with_forced_timeout_scenario(),
            test_instance.test_retrieval_successful_operation_with_timeout_manager(),
            test_instance.test_retrieval_import_error_prevention(),
            test_instance.test_retrieval_with_kb_search_timeout_simulation(),
        ]

        for i, test in enumerate(tests, 1):
            try:
                print(f"\n--- Test {i}/{len(tests)} ---")
                await test
                print("✅ PASSED")
            except Exception as e:
                print(f"❌ FAILED: {e}")
                raise

        print("\n🎉 All integration tests passed!")

    asyncio.run(run_tests())
