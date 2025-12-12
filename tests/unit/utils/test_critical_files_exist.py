"""
Critical Files Existence Test

This test ensures that critical files required for the application to work
are present. It's designed to catch regressions where required files are
accidentally deleted or not included in deployments.

This is a lightweight test that only checks file existence without
importing modules, making it suitable for environments with import issues.
"""

from pathlib import Path

import pytest

# Mark all tests in this module
pytestmark = [pytest.mark.critical, pytest.mark.smoke, pytest.mark.unit]


class TestCriticalFiles:
    """Test that critical files exist in the filesystem."""

    def test_framework_tools_exceptions_file_exists(self):
        """
        Test that the framework/tools/exceptions.py file exists.

        REGRESSION PREVENTED: This file was missing, causing:
        1. tools.internal.retrieval import failure
        2. management_router import failure
        3. All /agent/{id}/* endpoints returning 404

        This test ensures the file is present in the filesystem.
        """
        file_path = Path("framework/tools/exceptions.py")

        assert file_path.exists(), (
            f"CRITICAL REGRESSION: {file_path} does not exist! "
            "This will cause router import failures and 404 errors on agent endpoints."
        )

        # Verify it's a file, not a directory
        assert file_path.is_file(), f"{file_path} exists but is not a file"

        # Verify it has content (not empty)
        assert file_path.stat().st_size > 0, f"{file_path} exists but is empty"

        print(f"✅ {file_path} exists and has content")

    def test_framework_tools_directory_structure(self):
        """Test that the framework/tools directory structure is correct."""
        framework_dir = Path("framework")
        tools_dir = Path("framework/tools")
        exceptions_file = Path("framework/tools/exceptions.py")

        assert framework_dir.exists(), "framework/ directory missing"
        assert framework_dir.is_dir(), "framework/ is not a directory"

        assert tools_dir.exists(), "framework/tools/ directory missing"
        assert tools_dir.is_dir(), "framework/tools/ is not a directory"

        assert exceptions_file.exists(), "framework/tools/exceptions.py missing"
        assert exceptions_file.is_file(), "framework/tools/exceptions.py is not a file"

        print("✅ Framework tools directory structure is correct")

    def test_exceptions_file_has_expected_content(self):
        """Test that the exceptions file contains expected content."""
        exceptions_file = Path("framework/tools/exceptions.py")

        assert exceptions_file.exists(), "framework/tools/exceptions.py does not exist"

        content = exceptions_file.read_text()

        # Check for expected imports and exports
        expected_strings = [
            "ToolError",
            "ToolExecutionError",
            "ToolNotFoundError",
            "ToolValidationError",
            "config.error_handling",  # Should import from here
        ]

        missing_strings = []
        for expected in expected_strings:
            if expected not in content:
                missing_strings.append(expected)

        if missing_strings:
            pytest.fail(
                f"framework/tools/exceptions.py missing expected content: {missing_strings}\n"
                f"File content preview:\n{content[:500]}..."
            )

        print("✅ exceptions.py has expected content")

    def test_critical_router_files_exist(self):
        """Test that critical router files exist."""
        critical_router_files = [
            "app/endpoints/management.py",
            "app/endpoints/execution.py",
            "app/endpoints/llm.py",
            "app/endpoints/capabilities.py",
            "app/endpoints/__init__.py",
        ]

        missing_files = []
        for file_path in critical_router_files:
            path = Path(file_path)
            if not path.exists():
                missing_files.append(file_path)
            elif not path.is_file():
                missing_files.append(f"{file_path} (not a file)")

        if missing_files:
            pytest.fail(f"Critical router files missing: {missing_files}")

        print(f"✅ All {len(critical_router_files)} critical router files exist")

    def test_main_app_file_exists(self):
        """Test that main.py exists and contains router includes."""
        main_file = Path("main.py")

        assert main_file.exists(), "main.py does not exist"
        assert main_file.is_file(), "main.py is not a file"

        content = main_file.read_text()

        # Check for router include patterns
        expected_patterns = [
            "include_router",
            "management_router",
            "execution_router",
        ]

        missing_patterns = []
        for pattern in expected_patterns:
            if pattern not in content:
                missing_patterns.append(pattern)

        if missing_patterns:
            pytest.fail(f"main.py missing expected router patterns: {missing_patterns}")

        print("✅ main.py exists and includes routers")


class TestRegressionDocumentation:
    """Document the regression and verify the fix is in place."""

    def test_regression_fix_documentation(self):
        """
        Document the regression that was fixed and verify the fix is present.

        This test serves as documentation for future developers.
        """
        regression_info = {
            "issue": "Missing framework/tools/exceptions.py module",
            "symptoms": [
                "tools.internal.retrieval import failure",
                "management_router import failure",
                "All /agent/{id}/* endpoints returning 404",
                "Only 4 routes registered instead of 111+",
            ],
            "root_cause": "framework.tools.exceptions module was missing",
            "solution": "Created framework/tools/exceptions.py re-exporting from framework.exceptions",
            "impact": "Critical endpoints like /agent/{id}/tools now work (200 vs 404)",
            "files_created": [
                "framework/tools/exceptions.py",
                "tests/unit/test_critical_files_exist.py",
                "tests/unit/test_router_import_regression.py",
                "tests/unit/test_framework_tools_exceptions_regression.py",
                "tests/unit/test_router_imports_smoke.py",
            ],
        }

        # Verify the fix is in place
        fix_file = Path("framework/tools/exceptions.py")
        assert fix_file.exists(), (
            f"REGRESSION DETECTED: The fix is not in place!\n"
            f"Missing file: {fix_file}\n"
            f"This will cause: {regression_info['symptoms']}"
        )

        # Verify this test file exists (meta-test)
        this_test = Path("tests/unit/utils/test_critical_files_exist.py")
        assert this_test.exists(), "This test file itself is missing!"

        print("📋 REGRESSION PREVENTION ACTIVE")
        print("=" * 50)
        print(f"Issue: {regression_info['issue']}")
        print(f"Solution: {regression_info['solution']}")
        print("Status: ✅ Fix is in place")
        print(f"Files monitoring: {len(regression_info['files_created'])} test files")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
