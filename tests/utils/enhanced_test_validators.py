"""
Enhanced Test Validators Module

This module provides comprehensive validation utilities for the agentic framework test suite.
It replaces weak assertions with semantic validation using jsonschema and stronger checks.

Key Features:
- Semantic validation of agent responses
- Schema validation for structured data
- Event sequence validation
- Performance metrics validation
- Error pattern detection
- Content quality assessment
"""

import json
import re
from typing import Any, Dict, List, Optional, Union, Callable
from dataclasses import dataclass
from enum import Enum
import jsonschema
from jsonschema import validate, ValidationError
import pytest


class ValidationSeverity(Enum):
    """Severity levels for validation failures."""
    CRITICAL = "critical"
    ERROR = "error"
    WARNING = "warning"
    INFO = "info"


@dataclass
class ValidationResult:
    """Result of a validation check."""
    passed: bool
    severity: ValidationSeverity
    message: str
    details: Optional[Dict[str, Any]] = None
    expected: Optional[Any] = None
    actual: Optional[Any] = None


class AgentResponseValidator:
    """Validates agent responses with semantic checks."""
    
    # Schema for basic agent response structure
    AGENT_RESPONSE_SCHEMA = {
        "type": "object",
        "properties": {
            "content": {"type": "string", "minLength": 1},
            "status": {"type": "string", "enum": ["success", "error", "partial"]},
            "metadata": {"type": "object"},
            "timestamp": {"type": "string"},
            "execution_time": {"type": "number", "minimum": 0}
        },
        "required": ["content", "status"]
    }
    
    # Schema for tool execution results
    TOOL_RESULT_SCHEMA = {
        "type": "object",
        "properties": {
            "result": {"type": "string", "minLength": 1},
            "success": {"type": "boolean"},
            "tool_name": {"type": "string", "minLength": 1},
            "parameters": {"type": "object"},
            "execution_time": {"type": "number", "minimum": 0}
        },
        "required": ["result", "success", "tool_name"]
    }
    
    def __init__(self):
        self.validation_results = []
    
    def validate_response_structure(self, response: Dict[str, Any], 
                                  schema: Dict[str, Any] = None) -> ValidationResult:
        """Validate response structure against schema."""
        if schema is None:
            schema = self.AGENT_RESPONSE_SCHEMA
        
        try:
            validate(instance=response, schema=schema)
            return ValidationResult(
                passed=True,
                severity=ValidationSeverity.INFO,
                message="Response structure is valid",
                details={"schema": schema}
            )
        except ValidationError as e:
            return ValidationResult(
                passed=False,
                severity=ValidationSeverity.CRITICAL,
                message=f"Schema validation failed: {e.message}",
                details={"schema": schema, "error": str(e)},
                expected=schema,
                actual=response
            )
    
    def validate_content_quality(self, content: str, 
                               min_length: int = 10,
                               required_patterns: List[str] = None) -> ValidationResult:
        """Validate content quality and completeness."""
        if not content or len(content.strip()) < min_length:
            return ValidationResult(
                passed=False,
                severity=ValidationSeverity.ERROR,
                message=f"Content too short: {len(content)} < {min_length}",
                expected=f"Minimum {min_length} characters",
                actual=f"{len(content)} characters"
            )
        
        if required_patterns:
            missing_patterns = []
            for pattern in required_patterns:
                if not re.search(pattern, content, re.IGNORECASE):
                    missing_patterns.append(pattern)
            
            if missing_patterns:
                return ValidationResult(
                    passed=False,
                    severity=ValidationSeverity.ERROR,
                    message=f"Missing required patterns: {missing_patterns}",
                    expected=required_patterns,
                    actual=content
                )
        
        return ValidationResult(
            passed=True,
            severity=ValidationSeverity.INFO,
            message="Content quality is acceptable",
            details={"length": len(content), "patterns_checked": required_patterns}
        )
    
    def validate_mathematical_result(self, content: str, 
                                   expected_result: Union[int, float],
                                   tolerance: float = 0.01) -> ValidationResult:
        """Validate mathematical calculations in content."""
        # Extract numbers from content
        numbers = re.findall(r'-?\d+\.?\d*', content)
        
        if not numbers:
            return ValidationResult(
                passed=False,
                severity=ValidationSeverity.ERROR,
                message="No numerical result found in content",
                expected=expected_result,
                actual=content
            )
        
        # Check if expected result is present
        for num_str in numbers:
            try:
                num = float(num_str)
                if abs(num - expected_result) <= tolerance:
                    return ValidationResult(
                        passed=True,
                        severity=ValidationSeverity.INFO,
                        message=f"Mathematical result validated: {num}",
                        details={"found_numbers": numbers, "matched": num}
                    )
            except ValueError:
                continue
        
        return ValidationResult(
            passed=False,
            severity=ValidationSeverity.ERROR,
            message=f"Expected result {expected_result} not found",
            expected=expected_result,
            actual=numbers,
            details={"tolerance": tolerance}
        )


class EventSequenceValidator:
    """Validates event sequences and execution flows."""
    
    def __init__(self):
        self.validation_results = []
    
    def validate_event_sequence(self, events: List[Any], 
                              expected_types: List[str] = None,
                              min_events: int = 1) -> ValidationResult:
        """Validate event sequence structure and flow."""
        if len(events) < min_events:
            return ValidationResult(
                passed=False,
                severity=ValidationSeverity.ERROR,
                message=f"Insufficient events: {len(events)} < {min_events}",
                expected=f"Minimum {min_events} events",
                actual=f"{len(events)} events"
            )
        
        if expected_types:
            # Handle Event objects with .type attribute
            event_types = []
            for event in events:
                if hasattr(event, 'type'):
                    event_types.append(event.type.value if hasattr(event.type, 'value') else str(event.type))
                elif isinstance(event, dict):
                    event_types.append(event.get('type', 'unknown'))
                else:
                    event_types.append('unknown')
            
            missing_types = set(expected_types) - set(event_types)
            
            if missing_types:
                return ValidationResult(
                    passed=False,
                    severity=ValidationSeverity.ERROR,
                    message=f"Missing event types: {missing_types}",
                    expected=expected_types,
                    actual=event_types
                )
        
        return ValidationResult(
            passed=True,
            severity=ValidationSeverity.INFO,
            message="Event sequence is valid",
            details={"event_count": len(events), "types": event_types if expected_types else None}
        )
    
    def validate_streaming_consistency(self, events: List[Any], 
                                     stream_enabled: bool) -> ValidationResult:
        """Validate streaming behavior consistency."""
        if not events:
            return ValidationResult(
                passed=False,
                severity=ValidationSeverity.ERROR,
                message="No events to validate streaming consistency"
            )
        
        if stream_enabled:
            # Should have multiple events for streaming
            if len(events) < 2:
                return ValidationResult(
                    passed=False,
                    severity=ValidationSeverity.WARNING,
                    message="Streaming enabled but only one event received",
                    expected="Multiple events for streaming",
                    actual=f"{len(events)} events"
                )
        else:
            # Should have minimal events for non-streaming
            if len(events) > 5:  # Arbitrary threshold
                return ValidationResult(
                    passed=False,
                    severity=ValidationSeverity.WARNING,
                    message="Non-streaming mode but many events received",
                    expected="Minimal events for non-streaming",
                    actual=f"{len(events)} events"
                )
        
        return ValidationResult(
            passed=True,
            severity=ValidationSeverity.INFO,
            message="Streaming consistency validated",
            details={"stream_enabled": stream_enabled, "event_count": len(events)}
        )


class PerformanceValidator:
    """Validates performance metrics and timing."""
    
    def validate_execution_time(self, execution_time: float, 
                              max_time: float = 30.0,
                              warn_time: float = 10.0) -> ValidationResult:
        """Validate execution time is within acceptable bounds."""
        if execution_time > max_time:
            return ValidationResult(
                passed=False,
                severity=ValidationSeverity.CRITICAL,
                message=f"Execution time exceeded maximum: {execution_time}s > {max_time}s",
                expected=f"≤ {max_time}s",
                actual=f"{execution_time}s"
            )
        
        if execution_time > warn_time:
            return ValidationResult(
                passed=True,
                severity=ValidationSeverity.WARNING,
                message=f"Execution time is slow: {execution_time}s > {warn_time}s",
                expected=f"≤ {warn_time}s",
                actual=f"{execution_time}s"
            )
        
        return ValidationResult(
            passed=True,
            severity=ValidationSeverity.INFO,
            message=f"Execution time is acceptable: {execution_time}s",
            details={"execution_time": execution_time}
        )


class TestAssertionHelper:
    """Helper class for enhanced test assertions."""
    
    def __init__(self):
        self.agent_validator = AgentResponseValidator()
        self.event_validator = EventSequenceValidator()
        self.performance_validator = PerformanceValidator()
    
    def assert_valid_agent_response(self, response: Dict[str, Any], 
                                  schema: Dict[str, Any] = None,
                                  min_content_length: int = 10,
                                  required_patterns: List[str] = None):
        """Assert that agent response is valid with comprehensive checks."""
        # Structure validation
        structure_result = self.agent_validator.validate_response_structure(response, schema)
        if not structure_result.passed:
            pytest.fail(f"Response structure invalid: {structure_result.message}")
        
        # Content quality validation
        content = response.get('content', '')
        content_result = self.agent_validator.validate_content_quality(
            content, min_content_length, required_patterns
        )
        if not content_result.passed:
            pytest.fail(f"Content quality invalid: {content_result.message}")
        
        # Status validation
        status = response.get('status', 'unknown')
        if status not in ['success', 'error', 'partial']:
            pytest.fail(f"Invalid status: {status}")
    
    def assert_mathematical_result(self, content: str, expected_result: Union[int, float],
                                 tolerance: float = 0.01):
        """Assert that mathematical result is correct."""
        result = self.agent_validator.validate_mathematical_result(content, expected_result, tolerance)
        if not result.passed:
            pytest.fail(f"Mathematical result invalid: {result.message}")
    
    def assert_valid_event_sequence(self, events: List[Any], 
                                  expected_types: Optional[List[str]] = None,
                                  min_events: int = 1,
                                  stream_enabled: bool = False):
        """Assert that event sequence is valid."""
        # Sequence validation
        sequence_result = self.event_validator.validate_event_sequence(events, expected_types, min_events)
        if not sequence_result.passed:
            pytest.fail(f"Event sequence invalid: {sequence_result.message}")
        
        # Streaming consistency
        streaming_result = self.event_validator.validate_streaming_consistency(events, stream_enabled)
        if not streaming_result.passed and streaming_result.severity == ValidationSeverity.ERROR:
            pytest.fail(f"Streaming consistency invalid: {streaming_result.message}")
    
    def assert_performance_acceptable(self, execution_time: float, 
                                    max_time: float = 30.0,
                                    warn_time: float = 10.0):
        """Assert that performance is acceptable."""
        result = self.performance_validator.validate_execution_time(execution_time, max_time, warn_time)
        if not result.passed:
            pytest.fail(f"Performance unacceptable: {result.message}")


# Global helper instance for easy importing
assertion_helper = TestAssertionHelper()

# Convenience functions for common assertions
def assert_valid_agent_response(response: Dict[str, Any], **kwargs):
    """Convenience function for agent response validation."""
    assertion_helper.assert_valid_agent_response(response, **kwargs)

def assert_mathematical_result(content: str, expected_result: Union[int, float], **kwargs):
    """Convenience function for mathematical result validation."""
    assertion_helper.assert_mathematical_result(content, expected_result, **kwargs)

def assert_valid_event_sequence(events: List[Dict[str, Any]], **kwargs):
    """Convenience function for event sequence validation."""
    assertion_helper.assert_valid_event_sequence(events, **kwargs)

def assert_performance_acceptable(execution_time: float, **kwargs):
    """Convenience function for performance validation."""
    assertion_helper.assert_performance_acceptable(execution_time, **kwargs) 