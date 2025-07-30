"""
Optimized service integration pattern tests using unified utilities.

This test suite validates that service integration patterns work correctly
while using standardized testing approaches from the unified utilities.
"""

import pytest
from unittest.mock import AsyncMock

from framework.services.service_registry import ServiceRegistry
from tests.utils.unified_test_utils import TestServiceFactory, TestAssertions


class TestServiceIntegrationPatterns:
    """Test service integration patterns with unified utilities."""
    
    def test_agent_llm_service_access_pattern(self, isolated_service_registry, test_assertions):
        """Test the pattern used in framework/agents/agent.py."""
        from framework.llm.llm_service import LLMService
        
        # Use unified test factory
        services = TestServiceFactory.setup_minimal_test_environment()
        mock_llm = services['llm_service']
        
        # Test the exact pattern from agent.py line 278
        try:
            llm_service = ServiceRegistry.get('llm_service', LLMService)
            assert llm_service is mock_llm
            test_assertions.assert_service_registered('llm_service')
        except Exception as e:
            pytest.fail(f"Agent LLM service access pattern failed: {e}")
    
    def test_knowledge_base_llm_service_pattern(self, isolated_service_registry):
        """Test the pattern used in framework/knowledge/knowledge_base.py.""" 
        from framework.llm.llm_service import LLMService
        
        # Use unified test factory
        services = TestServiceFactory.setup_minimal_test_environment()
        mock_llm = services['llm_service']
        
        # Test the exact pattern from knowledge_base.py line 311
        try:
            llm_service = ServiceRegistry.get('llm_service', LLMService)
            assert llm_service is mock_llm
        except ValueError:
            pytest.fail("Knowledge base should have found the LLM service")
        except Exception as e:
            pytest.fail(f"Knowledge base LLM service access pattern failed: {e}")
    
    def test_vision_analyzer_service_pattern(self, isolated_service_registry):
        """Test the pattern used in VisionAnalyzer initialization."""
        # Use unified test factory
        services = TestServiceFactory.setup_minimal_test_environment()
        mock_llm = services['llm_service']
        
        # Test VisionAnalyzer initialization pattern
        from framework.vision.analyzer import VisionAnalyzer
        
        try:
            analyzer = VisionAnalyzer()
            assert analyzer.llm_service is mock_llm
        except Exception as e:
            pytest.fail(f"VisionAnalyzer service access pattern failed: {e}")
    
    def test_vision_analyzer_missing_service_pattern(self, isolated_service_registry):
        """Test VisionAnalyzer graceful handling of missing service."""
        # Don't register any service - registry is clean from fixture
        
        from framework.vision.analyzer import VisionAnalyzer
        
        try:
            analyzer = VisionAnalyzer()
            assert analyzer.llm_service is None
        except Exception as e:
            pytest.fail(f"VisionAnalyzer should gracefully handle missing service: {e}")
    
    def test_test_framework_patterns(self, isolated_service_registry):
        """Test patterns used in test files."""
        # Use unified test factory
        services = TestServiceFactory.setup_minimal_test_environment()
        mock_llm = services['llm_service']
        
        # Test pattern used in tests (without type parameter)
        try:
            retrieved = ServiceRegistry.get('llm_service')
            assert retrieved is mock_llm
        except Exception as e:
            pytest.fail(f"Test framework service access pattern failed: {e}")
    
    def test_service_registration_during_startup(self, isolated_service_registry, test_assertions):
        """Test service registration patterns used during app startup."""
        # Use unified test factory for full environment
        services = TestServiceFactory.setup_clean_test_environment()
        
        # Verify all services are accessible
        test_assertions.assert_service_registered('llm_service')
        test_assertions.assert_service_registered('call_tracker')
        
        assert ServiceRegistry.get('llm_service') is services['llm_service']
        assert ServiceRegistry.get('call_tracker') is services['call_tracker']
    
    def test_service_error_messages_are_helpful(self, isolated_service_registry):
        """Test that error messages provide helpful debugging information."""
        ServiceRegistry.register('existing_service', 'mock_service')
        
        try:
            ServiceRegistry.get('missing_service')
            pytest.fail("Should have raised ValueError")
        except ValueError as e:
            error_msg = str(e)
            # Verify error message contains helpful information
            assert 'missing_service' in error_msg
            assert 'not found' in error_msg
            assert 'existing_service' in error_msg  # Shows available services
            assert 'initialize_app' in error_msg    # Suggests solution 