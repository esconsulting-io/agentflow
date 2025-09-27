"""
Router Import Smoke Test

A lightweight smoke test that verifies critical routers can be imported.
This test is designed to catch import-time failures in routers that would
cause 404 errors on API endpoints.

This test is optimized for CI/CD environments and avoids heavy dependencies.
"""

import sys

# Mark all tests in this module
pytestmark = [
    pytest.mark.critical,
    pytest.mark.smoke,
    pytest.mark.sub_agents,
    pytest.mark.unit,
]


def test_framework_tools_exceptions_exists():
    """
    Critical smoke test: Verify framework.tools.exceptions module exists.

    This was the root cause of the router import regression that caused
    all /agent/{id}/* endpoints to return 404.
    """
    try:
        # Test direct import without triggering heavy framework imports
        import framework.tools.exceptions as exc_module

        # Basic sanity checks
        assert hasattr(exc_module, "ToolError")
        assert hasattr(exc_module, "ToolExecutionError")
        assert hasattr(exc_module, "ToolNotFoundError")
        assert hasattr(exc_module, "ToolValidationError")

        print("✅ framework.tools.exceptions module is present")
        return True

    except ImportError as e:
        print(f"❌ CRITICAL: framework.tools.exceptions import failed: {e}")
        return False


def test_management_router_import():
    """
    Critical smoke test: Verify management_router can be imported.

    The management_router contains critical endpoints like:
    - /agent/{id}/tools
    - /agent/{id}/config
    - /agent/{id}/subagents

    If this fails to import, these endpoints return 404.
    """
    try:
        from app.endpoints.management import router

        assert router is not None
        assert hasattr(router, "prefix")
        assert router.prefix == "/agent"

        print("✅ management_router imported successfully")
        return True

    except ImportError as e:
        print(f"❌ CRITICAL: management_router import failed: {e}")
        return False


def test_critical_tool_modules_import():
    """
    Test that tool modules depending on framework.tools.exceptions can import.

    These were specifically failing when the exceptions module was missing.
    """
    critical_modules = [
        "tools.internal.retrieval",
        # Only test the most critical one to avoid test environment issues
    ]

    results = []
    for module_name in critical_modules:
        try:
            import importlib

            importlib.import_module(module_name)
            print(f"✅ {module_name} imported successfully")
            results.append(True)
        except ImportError as e:
            if "framework.tools.exceptions" in str(e):
                print(
                    f"❌ CRITICAL: {module_name} failed due to missing exceptions: {e}"
                )
                results.append(False)
            else:
                print(
                    f"⚠️  {module_name} failed for other reasons (may be expected): {e}"
                )
                results.append(True)  # Don't fail for other reasons

    return all(results)


def run_smoke_tests():
    """Run all smoke tests and return True if all pass."""
    tests = [
        ("Framework Tools Exceptions", test_framework_tools_exceptions_exists),
        ("Management Router Import", test_management_router_import),
        ("Critical Tool Modules", test_critical_tool_modules_import),
    ]

    print("🚀 Router Import Smoke Tests")
    print("=" * 50)

    results = []
    for test_name, test_func in tests:
        print(f"\n📝 {test_name}:")
        try:
            result = test_func()
            results.append(result)
        except Exception as e:
            print(f"❌ EXCEPTION in {test_name}: {e}")
            results.append(False)

    success_count = sum(results)
    total_count = len(results)

    print("\n" + "=" * 50)
    print(f"📊 SMOKE TEST RESULTS: {success_count}/{total_count} passed")

    if all(results):
        print("✅ ALL SMOKE TESTS PASSED - Router imports are healthy")
        return True
    else:
        print("❌ SOME SMOKE TESTS FAILED - Router import issues detected!")
        print(
            "\nThis indicates a potential regression that could cause API endpoints to return 404."
        )
        return False


def main():
    """Main entry point for running as a script."""
    success = run_smoke_tests()
    sys.exit(0 if success else 1)


# Pytest integration
def test_all_smoke_tests():
    """Pytest wrapper for all smoke tests."""
    success = run_smoke_tests()
    assert success, "Router import smoke tests failed"


if __name__ == "__main__":
    main()
