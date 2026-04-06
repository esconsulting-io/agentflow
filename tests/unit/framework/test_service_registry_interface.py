"""
Optimized ServiceRegistry interface tests using unified test utilities.

This test suite validates the ServiceRegistry interface to prevent breaking changes
while using consistent testing patterns from the unified utilities.
"""

from typing import Protocol

import pytest

from framework.services.service_registry import ServiceRegistry

# Mark all tests in this module
pytestmark = [
    pytest.mark.critical,
    pytest.mark.mock_only,
    pytest.mark.slow,
    pytest.mark.smoke,
    pytest.mark.unit,
]


class MockService:
    """Mock service for testing."""

    def __init__(self, name: str):
        self.name = name


class ServiceProtocol(Protocol):
    """Protocol for testing type hints."""

    name: str


class TestServiceRegistryInterface:
    """Test ServiceRegistry interface compatibility with unified utilities."""

    def test_register_and_get_basic(self, isolated_service_registry, test_assertions):  # noqa: ARG002
        """Test basic register and get functionality."""
        service = MockService("test_service")

        # Register service
        ServiceRegistry.register("test_service", service)

        # Get service without type hint
        retrieved = ServiceRegistry.get("test_service")
        assert retrieved is service
        assert retrieved.name == "test_service"

        # Use unified assertions
        test_assertions.assert_service_registered("test_service")

    def test_get_nonexistent_service_without_type(self, isolated_service_registry):  # noqa: ARG002
        """Test error handling for nonexistent service without type."""
        with pytest.raises(ValueError) as exc_info:
            ServiceRegistry.get("nonexistent_service")

        error_msg = str(exc_info.value)
        assert "Service 'nonexistent_service' not found" in error_msg
        assert "Available services: []" in error_msg
        assert "Did you forget to call get_application()?" in error_msg

    def test_get_nonexistent_service_with_type(self, isolated_service_registry):  # noqa: ARG002
        """Test error handling for nonexistent service with type parameter."""
        with pytest.raises(ValueError) as exc_info:
            ServiceRegistry.get("nonexistent_service", ServiceProtocol)

        error_msg = str(exc_info.value)
        assert "Service 'nonexistent_service' not found" in error_msg
        assert "Available services: []" in error_msg

    def test_service_lifecycle_methods(self, isolated_service_registry, test_assertions):  # noqa: ARG002
        """Test has(), all(), and clear() methods."""
        # Test empty state
        test_assertions.assert_service_not_registered("test_service")
        assert ServiceRegistry.all() == {}

        # Register services
        service1 = MockService("service1")
        service2 = MockService("service2")

        ServiceRegistry.register("service1", service1)
        ServiceRegistry.register("service2", service2)

        # Test has() method
        test_assertions.assert_service_registered("service1")
        test_assertions.assert_service_registered("service2")

        # Test all() method
        all_services = ServiceRegistry.all()
        assert len(all_services) == 2
        assert all_services["service1"] is service1
        assert all_services["service2"] is service2

        # Test clear() method
        ServiceRegistry.clear()
        test_assertions.assert_service_not_registered("service1")
        test_assertions.assert_service_not_registered("service2")
        assert ServiceRegistry.all() == {}
