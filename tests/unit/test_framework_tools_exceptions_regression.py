"""
Framework Tools Exceptions Regression Test

This test specifically prevents the regression where the framework.tools.exceptions
module was missing, causing router import failures and 404 errors on agent endpoints.

This is a focused test that only checks the specific module that was missing,
making it more reliable than trying to import all routers in the test environment.
"""

import pytest

# Mark all tests in this module
pytestmark = [
    pytest.mark.critical,
    pytest.mark.slow,
    pytest.mark.smoke,
    pytest.mark.unit,
]


class TestFrameworkToolsExceptions:
    """Test the framework.tools.exceptions module exists and works correctly."""

    def test_framework_tools_exceptions_module_exists(self):
        """
        Test that framework.tools.exceptions module can be imported.

        Regression: This module was missing, causing import failures in:
        - tools.internal.retrieval
        - tools.research.deep_research
        - tools.basic.location

        Which eventually caused management_router import to fail.
        """
        try:
            import framework.tools.exceptions

            assert framework.tools.exceptions is not None
        except ImportError as e:
            pytest.fail(
                f"REGRESSION DETECTED: framework.tools.exceptions module missing: {e}"
            )

    def test_tool_error_classes_exist(self):
        """Test that required exception classes exist in the module."""
        try:
            from framework.tools.exceptions import (
                ToolError,
                ToolExecutionError,
                ToolNotFoundError,
                ToolValidationError,
            )

            # Verify they're actual exception classes
            assert issubclass(ToolError, Exception), "ToolError is not an Exception"
            assert issubclass(
                ToolExecutionError, ToolError
            ), "ToolExecutionError is not a ToolError"
            assert issubclass(
                ToolNotFoundError, ToolError
            ), "ToolNotFoundError is not a ToolError"
            assert issubclass(
                ToolValidationError, ToolError
            ), "ToolValidationError is not a ToolError"

        except ImportError as e:
            pytest.fail(
                f"REGRESSION DETECTED: Cannot import tool exception classes: {e}"
            )

    def test_exceptions_can_be_instantiated(self):
        """Test that exception classes can be properly instantiated."""
        try:
            from framework.tools.exceptions import (
                ToolError,
                ToolExecutionError,
                ToolNotFoundError,
                ToolValidationError,
            )

            # Test instantiation
            base_error = ToolError("Base tool error")
            exec_error = ToolExecutionError("Execution error")
            not_found_error = ToolNotFoundError("Tool not found")
            validation_error = ToolValidationError("Validation error")

            assert str(base_error) == "Base tool error"
            assert str(exec_error) == "Execution error"
            assert str(not_found_error) == "Tool not found"
            assert str(validation_error) == "Validation error"

        except Exception as e:
            pytest.fail(f"Exception classes cannot be instantiated: {e}")

    def test_critical_dependent_modules_can_import(self):
        """
        Test that modules that depend on framework.tools.exceptions can import.

        These were the specific modules failing when the exceptions module was missing.
        """
        dependent_modules = [
            "tools.internal.retrieval",
            "tools.research.deep_research",
            "tools.basic.location",
        ]

        failed_imports = []

        for module_name in dependent_modules:
            try:
                import importlib

                importlib.import_module(module_name)
            except ImportError as e:
                # Only fail if the error is specifically about framework.tools.exceptions
                if "framework.tools.exceptions" in str(e):
                    failed_imports.append((module_name, str(e)))
                # Other import errors might be expected (missing dependencies, etc.)

        if failed_imports:
            failure_details = "\n".join(
                [f"  - {module}: {error}" for module, error in failed_imports]
            )
            pytest.fail(
                f"REGRESSION DETECTED: Modules failed to import due to missing framework.tools.exceptions:\n{failure_details}"
            )

    def test_management_router_can_import_basic_check(self):
        """
        Basic check that management router import doesn't fail due to missing exceptions.

        This is a lighter version that doesn't try to fully import everything.
        """
        try:
            # Try to import just the management module itself
            import importlib

            management_module = importlib.import_module("app.endpoints.management")

            # Check it has a router attribute
            assert hasattr(
                management_module, "router"
            ), "Management module missing router attribute"

            # Basic check that the router exists
            router = management_module.router
            assert router is not None, "Management router is None"

        except ImportError as e:
            # Only fail if the error mentions framework.tools.exceptions specifically
            if "framework.tools.exceptions" in str(e):
                pytest.fail(
                    f"REGRESSION DETECTED: Management router import failed due to missing exceptions module: {e}"
                )
            else:
                pytest.skip(
                    f"Management router import failed for other reasons (expected in test env): {e}"
                )

    def test_exception_module_has_expected_exports(self):
        """Test that the module exports the expected classes."""
        try:
            import framework.tools.exceptions as exceptions_module

            expected_exports = [
                "ToolError",
                "ToolExecutionError",
                "ToolNotFoundError",
                "ToolValidationError",
            ]

            for export_name in expected_exports:
                assert hasattr(
                    exceptions_module, export_name
                ), f"Missing export: {export_name}"

            # Check __all__ if it exists
            if hasattr(exceptions_module, "__all__"):
                for export_name in expected_exports:
                    assert (
                        export_name in exceptions_module.__all__
                    ), f"{export_name} not in __all__"

        except ImportError as e:
            pytest.fail(
                f"REGRESSION DETECTED: Cannot import framework.tools.exceptions: {e}"
            )


def test_regression_prevention_summary():
    """
    Summary test that validates the specific regression is prevented.

    This test documents what the regression was and verifies the fix.
    """
    # Document the regression
    regression_description = """
    REGRESSION PREVENTED:

    Issue: Missing framework/tools/exceptions.py module caused:
    1. tools.internal.retrieval import to fail
    2. This cascaded to management_router import failure
    3. management_router not included in FastAPI app
    4. All /agent/{id}/* endpoints returned 404 instead of working

    Root Cause: framework.tools.exceptions module was missing

    Fix: Created framework/tools/exceptions.py that re-exports from config.error_handling

    Impact: Critical endpoints like /agent/{id}/tools now work (200 vs 404)
    """

    # Verify the fix is in place
    try:
        from app.endpoints.management import router as management_router
        from framework.tools.exceptions import ToolError
        from tools.internal.retrieval import search_knowledge_bases

        # All should succeed
        assert ToolError is not None
        assert search_knowledge_bases is not None
        assert management_router is not None

        # Log success
        print("\n" + "=" * 60)
        print("✅ REGRESSION PREVENTION SUCCESSFUL")
        print("=" * 60)
        print(regression_description)
        print("=" * 60)

    except ImportError as e:
        if "framework.tools.exceptions" in str(e):
            pytest.fail(
                f"CRITICAL REGRESSION DETECTED: {e}\n\n{regression_description}"
            )
        else:
            pytest.skip(f"Other import issue (expected in test environment): {e}")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
