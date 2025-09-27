"""
Router Import Regression Test

This test ensures that all API routers can be imported successfully and are
properly registered with the FastAPI application. It prevents regressions
where missing dependencies cause routers to fail import, leading to 404
errors for valid endpoints.

Regression: Missing framework.tools.exceptions module caused management_router
import failure, resulting in all agent-specific endpoints (like /agent/{id}/tools)
returning 404 instead of being properly registered.
"""

import importlib

import pytest

# Mark all tests in this module
pytestmark = [
    pytest.mark.critical,
    pytest.mark.slow,
    pytest.mark.smoke,
    pytest.mark.sub_agents,
    pytest.mark.unit,
]
from fastapi import APIRouter


class TestRouterImports:
    """Test that all endpoint routers can be imported successfully."""

    # Define all routers that should be importable
    EXPECTED_ROUTERS = [
        ("management_router", "app.endpoints.management", "router"),
        ("execution_router", "app.endpoints.execution", "router"),
        ("llm_router", "app.endpoints.llm", "router"),
        ("capabilities_router", "app.endpoints.capabilities", "router"),
        ("kb_router", "app.endpoints.kb", "router"),
        ("cancellation_router", "app.endpoints.cancellation", "router"),
        ("attachments_router", "app.endpoints.attachments", "router"),
        (
            "universal_attachments_router",
            "app.endpoints.attachments",
            "universal_router",
        ),
        ("prompts_router", "app.endpoints.prompts", "router"),
        ("tracked_data_points_router", "app.endpoints.tracked_data_points", "router"),
        ("s3_management_router", "app.endpoints.s3_management", "router"),
        ("approval_router", "app.endpoints.approval", "router"),
        ("rag_analytics_router", "app.endpoints.rag_analytics", "router"),
        ("rag_evaluation_dev_router", "app.endpoints.rag_evaluation_dev", "router"),
    ]

    def test_all_routers_can_be_imported(self):
        """
        Test that all expected routers can be imported without errors.

        This is the primary regression test - if any router fails to import
        due to missing dependencies (like framework.tools.exceptions), this
        test will catch it.
        """
        failed_imports = []
        successful_imports = []

        for router_name, module_path, attr_name in self.EXPECTED_ROUTERS:
            try:
                module = importlib.import_module(module_path)
                router = getattr(module, attr_name)

                # Verify it's actually a router
                assert isinstance(
                    router, APIRouter
                ), f"{router_name} is not an APIRouter instance"

                successful_imports.append(router_name)

            except Exception as e:
                failed_imports.append((router_name, module_path, str(e)))

        # Report results
        if failed_imports:
            failure_details = "\n".join(
                [
                    f"  - {name} ({module}): {error}"
                    for name, module, error in failed_imports
                ]
            )
            pytest.fail(
                f"Failed to import {len(failed_imports)} router(s):\n{failure_details}\n\n"
                f"Successfully imported: {successful_imports}"
            )

    def test_routers_have_expected_attributes(self):
        """Test that imported routers have expected FastAPI attributes."""
        for router_name, module_path, attr_name in self.EXPECTED_ROUTERS:
            try:
                module = importlib.import_module(module_path)
                router = getattr(module, attr_name)

                # Check router has required attributes
                assert hasattr(
                    router, "routes"
                ), f"{router_name} missing 'routes' attribute"
                assert hasattr(
                    router, "prefix"
                ), f"{router_name} missing 'prefix' attribute"
                assert hasattr(
                    router, "tags"
                ), f"{router_name} missing 'tags' attribute"

                # Verify routes is a list
                assert isinstance(
                    router.routes, list
                ), f"{router_name} routes is not a list"

                # If routes exist, verify they have paths
                if router.routes:
                    for route in router.routes[:3]:  # Check first few routes
                        assert hasattr(
                            route, "path"
                        ), f"{router_name} route missing path attribute"

            except ImportError as e:
                pytest.skip(f"Skipping {router_name} - import failed: {e}")

    def test_critical_agent_management_router(self):
        """
        Specific test for management_router which was the cause of the original regression.

        This router contains critical endpoints like /agent/{id}/tools, /agent/{id}/config, etc.
        """
        try:
            from app.endpoints.management import router as management_router

            # Verify it's properly configured
            assert isinstance(management_router, APIRouter)
            assert management_router.prefix == "/agent"
            assert "agent-management" in management_router.tags

            # Verify it has expected routes (should be > 10 routes for agent management)
            assert (
                len(management_router.routes) >= 10
            ), f"Management router has too few routes: {len(management_router.routes)}"

            # Check for specific critical endpoints
            route_paths = [
                route.path
                for route in management_router.routes
                if hasattr(route, "path")
            ]

            critical_paths = [
                "/{agent_id}/tools",  # The endpoint that was failing
                "/{agent_id}/config",
                "/{agent_id}/subagents",
                "/{agent_id}",
            ]

            missing_paths = [path for path in critical_paths if path not in route_paths]

            if missing_paths:
                pytest.fail(
                    f"Management router missing critical paths: {missing_paths}\n"
                    f"Available paths: {route_paths}"
                )

        except ImportError as e:
            pytest.fail(
                f"Critical regression: management_router cannot be imported: {e}"
            )

    def test_framework_tools_exceptions_module_exists(self):
        """
        Test that the framework.tools.exceptions module exists and has required exceptions.

        This was the root cause of the original regression.
        """
        try:
            from framework.tools.exceptions import (
                ToolError,
                ToolExecutionError,
                ToolNotFoundError,
                ToolValidationError,
            )

            # Verify they're actual exception classes
            assert issubclass(
                ToolError, Exception
            ), "ToolError is not an Exception subclass"
            assert issubclass(
                ToolExecutionError, ToolError
            ), "ToolExecutionError is not a ToolError subclass"
            assert issubclass(
                ToolNotFoundError, ToolError
            ), "ToolNotFoundError is not a ToolError subclass"
            assert issubclass(
                ToolValidationError, ToolError
            ), "ToolValidationError is not a ToolError subclass"

        except ImportError as e:
            pytest.fail(
                f"Regression detected: framework.tools.exceptions module missing: {e}"
            )

    def test_app_endpoints_init_module_exports(self):
        """Test that app.endpoints.__init__.py exports all expected routers."""
        try:
            from app.endpoints import (
                attachments_router,
                cancellation_router,
                capabilities_router,
                execution_router,
                kb_router,
                llm_router,
                management_router,
                prompts_router,
                rag_analytics_router,
                rag_evaluation_dev_router,
                s3_management_router,
                tracked_data_points_router,
                universal_attachments_router,
            )

            routers = [
                management_router,
                execution_router,
                llm_router,
                capabilities_router,
                kb_router,
                cancellation_router,
                attachments_router,
                universal_attachments_router,
                prompts_router,
                tracked_data_points_router,
                s3_management_router,
                rag_analytics_router,
                rag_evaluation_dev_router,
            ]

            # Verify all are APIRouter instances
            for router in routers:
                assert isinstance(
                    router, APIRouter
                ), f"Router {router} is not an APIRouter instance"

        except ImportError as e:
            pytest.fail(f"Failed to import routers from app.endpoints: {e}")


class TestRouterRegistration:
    """Test router registration and route availability."""

    def test_router_route_counts(self):
        """Test that routers have reasonable route counts."""
        expected_min_routes = {
            "management_router": 15,  # Agent management has many endpoints
            "execution_router": 5,  # Execution endpoints
            "llm_router": 2,  # Chat and recommend
            "capabilities_router": 4,  # Four capabilities
            "kb_router": 3,  # Basic KB operations
        }

        for router_name, module_path, attr_name in self.EXPECTED_ROUTERS:
            if router_name in expected_min_routes:
                try:
                    module = importlib.import_module(module_path)
                    router = getattr(module, attr_name)

                    min_expected = expected_min_routes[router_name]
                    actual_count = len(router.routes)

                    assert (
                        actual_count >= min_expected
                    ), f"{router_name} has {actual_count} routes, expected at least {min_expected}"

                except ImportError:
                    pytest.skip(f"Skipping {router_name} - import failed")

    def test_agent_specific_endpoints_patterns(self):
        """Test that agent-specific endpoints follow expected URL patterns."""
        try:
            from app.endpoints.management import router as management_router

            route_paths = [
                route.path
                for route in management_router.routes
                if hasattr(route, "path")
            ]

            # Check for agent ID parameter pattern
            agent_id_routes = [path for path in route_paths if "{agent_id}" in path]

            assert (
                len(agent_id_routes) >= 10
            ), f"Expected at least 10 agent-specific routes, found {len(agent_id_routes)}"

            # Check for specific patterns that were failing
            expected_patterns = [
                "/{agent_id}/tools",
                "/{agent_id}/config",
                "/{agent_id}/subagents",
                "/{agent_id}",
            ]

            for pattern in expected_patterns:
                matching_routes = [path for path in route_paths if path == pattern]
                assert (
                    len(matching_routes) >= 1
                ), f"No routes found matching pattern: {pattern}"

        except ImportError:
            pytest.skip("Management router not available")

    def test_route_prefixes_are_consistent(self):
        """Test that router prefixes follow expected conventions."""
        prefix_expectations = {
            "management_router": "/agent",
            "execution_router": "/agent",
            "capabilities_router": "/agent",
            "llm_router": "/api/llm",
            "kb_router": "/api/knowledge-bases",
            "approval_router": "/api/approvals",
        }

        for router_name, module_path, attr_name in self.EXPECTED_ROUTERS:
            if router_name in prefix_expectations:
                try:
                    module = importlib.import_module(module_path)
                    router = getattr(module, attr_name)

                    expected_prefix = prefix_expectations[router_name]
                    actual_prefix = getattr(router, "prefix", "")

                    assert (
                        actual_prefix == expected_prefix
                    ), f"{router_name} has prefix '{actual_prefix}', expected '{expected_prefix}'"

                except ImportError:
                    pytest.skip(f"Skipping {router_name} - import failed")


class TestRegressionSpecific:
    """Tests specifically for the framework.tools.exceptions regression."""

    def test_tools_internal_retrieval_can_import(self):
        """Test that tools.internal.retrieval can import (was failing before fix)."""
        try:
            from tools.internal.retrieval import search_knowledge_bases

            assert callable(search_knowledge_bases)
        except ImportError as e:
            pytest.fail(f"tools.internal.retrieval import failed: {e}")

    def test_dependent_modules_can_import(self):
        """Test that modules depending on framework.tools.exceptions can import."""
        dependent_modules = [
            "tools.internal.retrieval",
            "tools.research.deep_research",
            "tools.basic.location",
        ]

        failed_imports = []

        for module_name in dependent_modules:
            try:
                importlib.import_module(module_name)
            except ImportError as e:
                failed_imports.append((module_name, str(e)))

        if failed_imports:
            failure_details = "\n".join(
                [f"  - {module}: {error}" for module, error in failed_imports]
            )
            pytest.fail(
                f"Modules depending on framework.tools.exceptions failed to import:\n{failure_details}"
            )

    def test_main_app_can_import_all_routers(self):
        """Test that main.py can import all routers (end-to-end import test)."""
        try:
            # This simulates the import pattern used in main.py
            from app.endpoints import (
                attachments_router,
                cancellation_router,
                capabilities_router,
                execution_router,
                llm_router,
                management_router,
                prompts_router,
                rag_analytics_router,
                rag_evaluation_dev_router,
                s3_management_router,
                tracked_data_points_router,
                universal_attachments_router,
            )
            from app.endpoints import kb_router as agent_kb_router
            from app.endpoints.approval import router as approval_router

            # All should be APIRouter instances
            all_routers = [
                attachments_router,
                cancellation_router,
                capabilities_router,
                execution_router,
                llm_router,
                management_router,  # This was the problematic one
                prompts_router,
                rag_analytics_router,
                rag_evaluation_dev_router,
                s3_management_router,
                tracked_data_points_router,
                universal_attachments_router,
                agent_kb_router,
                approval_router,
            ]

            for router in all_routers:
                assert isinstance(
                    router, APIRouter
                ), f"Router {router} is not an APIRouter"

            # Verify the critical one has routes
            assert len(management_router.routes) > 0, "Management router has no routes"

        except ImportError as e:
            pytest.fail(f"main.py router import pattern failed: {e}")


# Performance test to ensure imports don't take too long
class TestImportPerformance:
    """Test that router imports are reasonably fast."""

    def test_router_import_speed(self):
        """Test that all routers can be imported within reasonable time."""
        import time

        start_time = time.time()

        # Import all routers
        try:
            from app.endpoints import (
                capabilities_router,
                execution_router,
                llm_router,
                management_router,
            )
        except ImportError:
            pytest.skip("Router imports failed - expected in broken state")

        end_time = time.time()
        import_duration = end_time - start_time

        # Should import in under 5 seconds (generous limit)
        assert (
            import_duration < 5.0
        ), f"Router imports took {import_duration:.2f}s - too slow"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
