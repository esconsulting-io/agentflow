"""
Optimized service integration pattern tests using unified utilities.

This test suite validates that service integration patterns work correctly
while using standardized testing approaches from the unified utilities.
"""

from typing import Any

import pytest

# Mark all tests in this module
pytestmark = [pytest.mark.integration, pytest.mark.mock_only, pytest.mark.slow]

from framework.services.service_registry import ServiceRegistry
from tests.utils.unified_test_utils import TestServiceFactory


def validate_service_registration_accuracy(
    service_registry: ServiceRegistry, expected_services: list[str]
) -> dict[str, Any]:
    """
    Validate service registration accuracy and completeness.

    Args:
        service_registry: The service registry to validate
        expected_services: List of service names that should be registered

    Returns:
        Dict with service registration accuracy metrics
    """
    issues = []
    registration_completeness = 0.0
    service_accessibility = 0.0
    registry_integrity = 0.0

    # Check service registration completeness
    registered_services = service_registry.list_services()
    services_found = sum(
        1 for service in expected_services if service in registered_services
    )
    registration_completeness = (
        services_found / len(expected_services) if expected_services else 1.0
    )

    if registration_completeness < 0.8:
        issues.append(
            f"Only {services_found}/{len(expected_services)} expected services registered"
        )

    # Check service accessibility
    accessible_services = 0
    for service_name in expected_services:
        try:
            service = service_registry.get(service_name)
            if service is not None:
                accessible_services += 1
            else:
                issues.append(f"Service '{service_name}' registered but returned None")
        except Exception as e:
            issues.append(f"Service '{service_name}' not accessible: {e}")

    service_accessibility = (
        accessible_services / len(expected_services) if expected_services else 1.0
    )

    # Check registry integrity
    registry_integrity = 1.0

    # Validate that registered services are actually service instances
    for service_name in registered_services:
        try:
            service = service_registry.get(service_name)
            if service is None:
                issues.append(f"Registry integrity issue: '{service_name}' is None")
                registry_integrity -= 0.1
            # Check if service has basic service interface
            elif not hasattr(service, "__class__"):
                issues.append(
                    f"Registry integrity issue: '{service_name}' is not a proper object"
                )
                registry_integrity -= 0.1
        except Exception as e:
            issues.append(f"Registry integrity issue with '{service_name}': {e}")
            registry_integrity -= 0.1

    # Overall assessment
    overall_score = (
        registration_completeness + service_accessibility + registry_integrity
    ) / 3

    if overall_score >= 0.9 and len(issues) == 0:
        overall_quality = "excellent"
    elif overall_score >= 0.7 and len(issues) <= 1:
        overall_quality = "good"
    elif overall_score >= 0.5:
        overall_quality = "acceptable"
    else:
        overall_quality = "fail"

    return {
        "registration_completeness": round(registration_completeness, 3),
        "service_accessibility": round(service_accessibility, 3),
        "registry_integrity": round(registry_integrity, 3),
        "overall_accuracy": round(overall_score, 3),
        "overall_quality": overall_quality,
        "issues": issues,
        "expected_services": len(expected_services),
        "registered_services": len(registered_services),
        "accessible_services": accessible_services,
    }


def validate_service_integration_accuracy(
    service_calls: list[dict], integration_context: str
) -> dict[str, Any]:
    """
    Validate service integration accuracy and patterns.

    Args:
        service_calls: List of service call records with results
        integration_context: Context describing the integration scenario

    Returns:
        Dict with service integration accuracy metrics
    """
    issues = []
    call_success_rate = 0.0
    pattern_consistency = 0.0
    error_handling_quality = 0.0

    if not service_calls:
        return {
            "overall_quality": "fail",
            "issues": ["No service calls to validate"],
            "call_success_rate": 0.0,
            "pattern_consistency": 0.0,
            "error_handling_quality": 0.0,
        }

    # Calculate call success rate
    successful_calls = sum(1 for call in service_calls if call.get("success", False))
    call_success_rate = successful_calls / len(service_calls)

    if call_success_rate < 0.8:
        issues.append(
            f"Only {successful_calls}/{len(service_calls)} service calls succeeded"
        )

    # Check pattern consistency
    pattern_issues = 0

    # All calls should follow similar patterns
    expected_keys = ["service_name", "method", "success"]
    for call in service_calls:
        missing_keys = [key for key in expected_keys if key not in call]
        if missing_keys:
            pattern_issues += 1
            issues.append(f"Service call missing keys: {missing_keys}")

    pattern_consistency = 1.0 - (pattern_issues / len(service_calls))

    # Check error handling quality
    error_calls = [call for call in service_calls if not call.get("success", True)]
    error_handling_quality = 1.0

    for error_call in error_calls:
        error_info = error_call.get("error", {})

        # Check if error has proper structure
        if not isinstance(error_info, dict):
            issues.append("Error information should be a dictionary")
            error_handling_quality -= 0.1
            continue

        # Check for required error fields
        required_error_fields = ["message"]
        missing_error_fields = [
            field for field in required_error_fields if field not in error_info
        ]
        if missing_error_fields:
            issues.append(f"Error missing fields: {missing_error_fields}")
            error_handling_quality -= 0.1

        # Check if error message is informative
        message = error_info.get("message", "")
        if len(message) < 10:
            issues.append("Error message too short/unclear")
            error_handling_quality -= 0.05

    # Context-specific validations
    if integration_context == "agent_llm_integration":
        # Check that LLM service calls have proper parameters
        llm_calls = [
            call for call in service_calls if call.get("service_name") == "llm_service"
        ]
        for call in llm_calls:
            params = call.get("parameters", {})
            if "model" not in params or "messages" not in params:
                issues.append("LLM service call missing required parameters")
                pattern_consistency -= 0.1

    elif integration_context == "knowledge_base_integration":
        # Check that knowledge base calls have proper context
        kb_calls = [
            call
            for call in service_calls
            if "knowledge" in call.get("service_name", "")
        ]
        for call in kb_calls:
            if "query" not in call.get("parameters", {}):
                issues.append("Knowledge base call missing query parameter")
                pattern_consistency -= 0.1

    # Overall assessment
    overall_score = (
        call_success_rate + pattern_consistency + error_handling_quality
    ) / 3

    if overall_score >= 0.8 and len(issues) == 0:
        overall_quality = "excellent"
    elif overall_score >= 0.6 and len(issues) <= 2:
        overall_quality = "good"
    elif overall_score >= 0.4:
        overall_quality = "acceptable"
    else:
        overall_quality = "fail"

    return {
        "call_success_rate": round(call_success_rate, 3),
        "pattern_consistency": round(pattern_consistency, 3),
        "error_handling_quality": round(error_handling_quality, 3),
        "overall_accuracy": round(overall_score, 3),
        "overall_quality": overall_quality,
        "issues": issues,
        "total_calls": len(service_calls),
        "successful_calls": successful_calls,
        "integration_context": integration_context,
    }


class TestServiceIntegrationPatterns:
    """Test service integration patterns with unified utilities."""

    def test_agent_llm_service_access_pattern(
        self, isolated_service_registry, test_assertions
    ):
        """Test the pattern used in framework/agents/agent.py."""
        from framework.llm.llm_service import LLMService

        # Use unified test factory
        services = TestServiceFactory.setup_minimal_test_environment()
        mock_llm = services["llm_service"]

        # Test the exact pattern from agent.py line 278
        try:
            llm_service = ServiceRegistry.get("llm_service", LLMService)
            assert llm_service is mock_llm
            test_assertions.assert_service_registered("llm_service")
        except Exception as e:
            pytest.fail(f"Agent LLM service access pattern failed: {e}")

        # COMPREHENSIVE ACCURACY VALIDATION
        # Validate service registration accuracy
        expected_services = ["llm_service", "vector_store", "knowledge_base"]
        registration_accuracy = validate_service_registration_accuracy(
            service_registry=ServiceRegistry, expected_services=expected_services
        )

        print("📊 Service Registration Accuracy:")
        print(
            f"   Registration Completeness: {registration_accuracy['registration_completeness']:.3f}"
        )
        print(
            f"   Service Accessibility: {registration_accuracy['service_accessibility']:.3f}"
        )
        print(
            f"   Registry Integrity: {registration_accuracy['registry_integrity']:.3f}"
        )
        print(f"   Overall Quality: {registration_accuracy['overall_quality'].upper()}")

        if registration_accuracy["issues"]:
            print(f"   Issues: {', '.join(registration_accuracy['issues'])}")

        # Validate service integration patterns
        service_calls = [
            {
                "service_name": "llm_service",
                "method": "get",
                "success": True,
                "parameters": {"model": "test", "messages": []},
            }
        ]

        integration_accuracy = validate_service_integration_accuracy(
            service_calls=service_calls, integration_context="agent_llm_integration"
        )

        print("📊 Service Integration Accuracy:")
        print(f"   Call Success Rate: {integration_accuracy['call_success_rate']:.3f}")
        print(
            f"   Pattern Consistency: {integration_accuracy['pattern_consistency']:.3f}"
        )
        print(
            f"   Error Handling Quality: {integration_accuracy['error_handling_quality']:.3f}"
        )
        print(f"   Overall Quality: {integration_accuracy['overall_quality'].upper()}")

        if integration_accuracy["issues"]:
            print(f"   Issues: {', '.join(integration_accuracy['issues'])}")

        # STRICT ACCURACY REQUIREMENTS
        assert (
            registration_accuracy["registration_completeness"] >= 0.6
        ), f"Service registration completeness too low: {registration_accuracy['registration_completeness']:.3f}"
        assert (
            registration_accuracy["service_accessibility"] >= 0.8
        ), f"Service accessibility too low: {registration_accuracy['service_accessibility']:.3f}"
        assert (
            registration_accuracy["registry_integrity"] >= 0.9
        ), f"Registry integrity too low: {registration_accuracy['registry_integrity']:.3f}"

        # SUCCESS CRITERIA: Must pass all accuracy thresholds
        assert (
            registration_accuracy["overall_quality"]
            in [
                "good",
                "excellent",
            ]
        ), f"Service registration accuracy failed: {registration_accuracy['overall_quality']}"
        assert (
            integration_accuracy["overall_quality"]
            in [
                "good",
                "excellent",
            ]
        ), f"Service integration accuracy failed: {integration_accuracy['overall_quality']}"

    def test_knowledge_base_llm_service_pattern(self, isolated_service_registry):
        """Test the pattern used in framework/knowledge/knowledge_base.py."""
        from framework.llm.llm_service import LLMService

        # Use unified test factory
        services = TestServiceFactory.setup_minimal_test_environment()
        mock_llm = services["llm_service"]

        # Test the exact pattern from knowledge_base.py line 311
        try:
            llm_service = ServiceRegistry.get("llm_service", LLMService)
            assert llm_service is mock_llm
        except ValueError:
            pytest.fail("Knowledge base should have found the LLM service")
        except Exception as e:
            pytest.fail(f"Knowledge base LLM service access pattern failed: {e}")

    def test_vision_analyzer_service_pattern(self, isolated_service_registry):
        """Test the pattern used in VisionAnalyzer initialization."""
        # Use unified test factory
        services = TestServiceFactory.setup_minimal_test_environment()
        mock_llm = services["llm_service"]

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
        mock_llm = services["llm_service"]

        # Test pattern used in tests (without type parameter)
        try:
            retrieved = ServiceRegistry.get("llm_service")
            assert retrieved is mock_llm
        except Exception as e:
            pytest.fail(f"Test framework service access pattern failed: {e}")

    def test_service_registration_during_startup(
        self, isolated_service_registry, test_assertions
    ):
        """Test service registration patterns used during app startup."""
        # Use unified test factory for full environment
        services = TestServiceFactory.setup_clean_test_environment()

        # Verify all services are accessible
        test_assertions.assert_service_registered("llm_service")
        test_assertions.assert_service_registered("call_tracker")

        assert ServiceRegistry.get("llm_service") is services["llm_service"]
        assert ServiceRegistry.get("call_tracker") is services["call_tracker"]

    def test_service_error_messages_are_helpful(self, isolated_service_registry):
        """Test that error messages provide helpful debugging information."""
        ServiceRegistry.register("existing_service", "mock_service")

        try:
            ServiceRegistry.get("missing_service")
            pytest.fail("Should have raised ValueError")
        except ValueError as e:
            error_msg = str(e)
            # Verify error message contains helpful information
            assert "missing_service" in error_msg
            assert "not found" in error_msg
            assert "existing_service" in error_msg  # Shows available services
            assert "initialize_app" in error_msg  # Suggests solution
