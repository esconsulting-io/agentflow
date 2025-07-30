"""
Optimized ServiceRegistry interface tests using unified test utilities.

This test suite validates the ServiceRegistry interface to prevent breaking changes
while using consistent testing patterns from the unified utilities.
"""

import pytest
from typing import Protocol

from framework.services.service_registry import ServiceRegistry
from tests.utils.unified_test_utils import TestServiceFactory, TestAssertions


class MockService:
    """Mock service for testing."""
    def __init__(self, name: str):
        self.name = name


class ServiceProtocol(Protocol):
    """Protocol for testing type hints."""
    name: str


class TestServiceRegistryInterface:
    """Test ServiceRegistry interface compatibility with unified utilities."""
    
    def test_register_and_get_basic(self, isolated_service_registry, test_assertions):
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
    
    def test_get_with_type_parameter(self, isolated_service_registry):
        """Test getting service with type parameter (critical for existing codebase)."""
        service = MockService("test_service")
        ServiceRegistry.register("test_service", service)
        
        # This is the critical interface used throughout the codebase
        retrieved = ServiceRegistry.get("test_service", ServiceProtocol)
        assert retrieved is service
        assert retrieved.name == "test_service"
    
    def test_get_nonexistent_service_without_type(self, isolated_service_registry):
        """Test error handling for nonexistent service without type."""
        with pytest.raises(ValueError) as exc_info:
            ServiceRegistry.get("nonexistent_service")
        
        error_msg = str(exc_info.value)
        assert "Service 'nonexistent_service' not found" in error_msg
        assert "Available services: []" in error_msg
        assert "Did you forget to call initialize_app()?" in error_msg
    
    def test_get_nonexistent_service_with_type(self, isolated_service_registry):
        """Test error handling for nonexistent service with type parameter."""
        with pytest.raises(ValueError) as exc_info:
            ServiceRegistry.get("nonexistent_service", ServiceProtocol)
        
        error_msg = str(exc_info.value)
        assert "Service 'nonexistent_service' not found" in error_msg
        assert "Available services: []" in error_msg
    
    def test_service_lifecycle_methods(self, isolated_service_registry, test_assertions):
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
    
    def test_existing_codebase_compatibility_patterns(self, isolated_service_registry):
        """Test the exact patterns used in the existing codebase."""
        from framework.llm.llm_service import LLMService
        
        # Use unified test factory
        services = TestServiceFactory.setup_minimal_test_environment()
        mock_llm = services['llm_service']
        
        # Test pattern from framework/agents/agent.py line 278
        retrieved = ServiceRegistry.get('llm_service', LLMService)
        assert retrieved is mock_llm
        
        # Test pattern from framework/knowledge/knowledge_base.py line 311  
        retrieved2 = ServiceRegistry.get('llm_service', LLMService)
        assert retrieved2 is mock_llm
        
        # Test pattern from tests (without type parameter)
        retrieved3 = ServiceRegistry.get('llm_service')
        assert retrieved3 is mock_llm
    
    def test_method_signature_compatibility(self, isolated_service_registry):
        """Test that ServiceRegistry.get() accepts both calling patterns."""
        service = MockService("test_service")
        ServiceRegistry.register("test_service", service)
        
        # Test single parameter call
        result1 = ServiceRegistry.get("test_service")
        assert result1 is service
        
        # Test two parameter call with None type
        result2 = ServiceRegistry.get("test_service", None)
        assert result2 is service
        
        # Test two parameter call with actual type
        result3 = ServiceRegistry.get("test_service", ServiceProtocol)
        assert result3 is service 