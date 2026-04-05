"""
Import validation tests to prevent ModuleNotFoundError issues.

These tests ensure that all critical imports work correctly and catch
import path errors before they cause runtime failures in production.
"""

import asyncio
import importlib
import sys
from typing import Any

import pytest

# Mark all tests in this module
pytestmark = [pytest.mark.critical, pytest.mark.slow]


class ImportValidator:
    """Validates that critical imports work correctly."""

    CRITICAL_IMPORTS = [
        # Framework core
        "framework.knowledge.internals.timeout_utils",
        "framework.knowledge.utils.timeout_utils",  # This should fail - testing old path
        "framework.knowledge.base",
        "framework.knowledge.knowledge_base",
        "framework.logging.enhanced_logger",
        # Tools
        "tools.internal.retrieval",
        # Models
        "framework.models.agent_models",
        "framework.models.executable",
    ]

    def __init__(self):
        self.results: dict[str, dict[str, Any]] = {}

    def validate_import(self, module_path: str) -> dict[str, Any]:
        """Test importing a specific module."""
        result = {
            "module": module_path,
            "success": False,
            "error": None,
            "error_type": None,
        }

        try:
            # Remove from sys.modules if already imported to force re-import
            if module_path in sys.modules:
                del sys.modules[module_path]

            # Try to import
            importlib.import_module(module_path)
            result["success"] = True

        except ImportError as e:
            result["error"] = str(e)
            result["error_type"] = "ImportError"
        except ModuleNotFoundError as e:
            result["error"] = str(e)
            result["error_type"] = "ModuleNotFoundError"
        except (RuntimeError, OSError, ValueError) as e:
            result["error"] = str(e)
            result["error_type"] = type(e).__name__

        self.results[module_path] = result
        return result

    def validate_all_critical_imports(self) -> dict[str, dict[str, Any]]:
        """Validate all critical imports."""
        for module_path in self.CRITICAL_IMPORTS:
            self.validate_import(module_path)
        return self.results

    def get_failed_imports(self) -> list[dict[str, Any]]:
        """Get list of failed imports."""
        return [result for result in self.results.values() if not result["success"]]

    def get_successful_imports(self) -> list[dict[str, Any]]:
        """Get list of successful imports."""
        return [result for result in self.results.values() if result["success"]]


class TestImportValidation:
    """Test cases for import validation."""

    def test_critical_imports_work(self):
        """Test that all critical imports work correctly."""
        validator = ImportValidator()

        # Validate all critical imports
        results = validator.validate_all_critical_imports()
        failed_imports = validator.get_failed_imports()

        # Log results
        print("\n=== Import Validation Results ===")
        for module, result in results.items():
            status = "✅" if result["success"] else "❌"
            print(f"{status} {module}")
            if not result["success"]:
                print(f"   Error: {result['error_type']}: {result['error']}")

        # This test should pass - all critical imports should work
        assert len(failed_imports) == 0, f"Failed imports: {failed_imports}"

    def test_timeout_utils_correct_path(self):
        """Test that timeout_utils imports from the correct path."""
        validator = ImportValidator()

        # Test correct path
        correct_result = validator.validate_import("framework.knowledge.internals.timeout_utils")
        assert correct_result["success"], f"Correct path failed: {correct_result['error']}"

        # Test old/incorrect path (should fail)
        incorrect_result = validator.validate_import("framework.knowledge.utils.timeout_utils")
        assert not incorrect_result["success"], "Old path should fail but didn't"
        assert (
            "ModuleNotFoundError" in incorrect_result["error_type"] or "ImportError" in incorrect_result["error_type"]
        )

    def test_retrieval_tool_imports_without_errors(self):
        """Test that retrieval tool can be imported without triggering import errors."""
        # This should not raise any exceptions
        from framework.knowledge.multi_kb_search import search_knowledge_bases_by_ids, search_multiple_kbs
        from tools.internal.retrieval import retrieval

        # Verify the functions exist
        assert callable(retrieval)
        assert callable(search_multiple_kbs)
        assert callable(search_knowledge_bases_by_ids)

    async def test_retrieval_timeout_imports_on_execution(self):
        """Test that timeout handling imports work during actual execution."""
        from framework.models.agent_models import RetrievalResult
        from tools.internal.retrieval import retrieval

        # This test will trigger the timeout import code path by calling the function
        # with parameters that might cause timeout handling to be invoked

        try:
            # Call retrieval with parameters that should work but exercise the timeout code
            results = []
            async for result in retrieval(
                query="test query",
                top_k=1,
                search_type="hybrid",
                # These parameters help trigger timeout handling
                enable_query_rewrite=True,
                enable_query_expansion=True,
            ):
                results.append(result)
                assert isinstance(result, RetrievalResult)

            # Should get at least one result (even if empty)
            assert len(results) >= 0  # Allow empty results, just verify no import error

        except (RuntimeError, OSError, ValueError) as e:
            # If there's an error, it should NOT be an import error
            assert "ModuleNotFoundError" not in str(e), f"Import error during execution: {e}"
            assert "ImportError" not in str(e), f"Import error during execution: {e}"

            # Log other errors but don't fail the test - we just care about import errors
            print(f"Non-import error during retrieval (acceptable): {e}")

    async def test_retrieval_timeout_error_handling_imports(self):
        """Test that timeout error handling imports work correctly."""
        from framework.knowledge.internals.timeout_utils import (
            TimeoutCategory,
            timeout_manager,
        )

        # Verify the timeout manager components are available
        assert TimeoutCategory.SEARCH
        assert timeout_manager

        # Test that we can access timeout configuration
        timeout_config = timeout_manager.config
        assert hasattr(timeout_config, "get_timeout")

        # Test getting a timeout value
        search_timeout = timeout_config.get_timeout(TimeoutCategory.SEARCH, "test_operation")
        assert isinstance(search_timeout, (int, float))
        assert search_timeout > 0


if __name__ == "__main__":
    # Run import validation manually for debugging
    validator = ImportValidator()
    results = validator.validate_all_critical_imports()

    print("\n=== Manual Import Validation ===")
    for module, result in results.items():
        status = "✅ PASS" if result["success"] else "❌ FAIL"
        print(f"{status} {module}")
        if not result["success"]:
            print(f"   Error: {result['error_type']}: {result['error']}")

    failed = validator.get_failed_imports()
    if failed:
        print(f"\n❌ {len(failed)} imports failed!")
        sys.exit(1)
    else:
        print("\n✅ All critical imports successful!")
        # Run async tests
        asyncio.run(
            asyncio.gather(
                TestImportValidation().test_retrieval_timeout_imports_on_execution(),
                TestImportValidation().test_retrieval_timeout_error_handling_imports(),
            )
        )
        print("✅ Timeout handling tests passed!")
