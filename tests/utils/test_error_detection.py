"""
Test Error Detection System

This module provides comprehensive error detection for tests, ensuring that
real errors are properly caught and tests fail appropriately instead of
masking failures with false positives.
"""

import re
from dataclasses import dataclass
from enum import Enum
from typing import Any

import pytest

# Mark all tests in this module
pytestmark = [pytest.mark.critical, pytest.mark.real_api, pytest.mark.streaming]


class ErrorSeverity(Enum):
    """Severity levels for detected errors."""

    CRITICAL = "critical"  # Should always fail the test
    ERROR = "error"  # Should fail the test unless explicitly expected
    WARNING = "warning"  # Should be logged but not fail test
    INFO = "info"  # Informational only


@dataclass
class DetectedError:
    """Represents a detected error in test execution."""

    error_type: str
    severity: ErrorSeverity
    message: str
    context: dict[str, Any] | None = None
    source: str | None = None

    def __str__(self) -> str:
        return f"[{self.severity.value.upper()}] {self.error_type}: {self.message}"


class ErrorDetector:
    """
    Comprehensive error detection system for tests.

    This class analyzes test execution logs, events, and outputs to detect
    real errors that should cause test failures instead of being masked.
    """

    def __init__(self):
        self.error_patterns = self._initialize_error_patterns()
        self.detected_errors: list[DetectedError] = []

    def _initialize_error_patterns(self) -> dict[str, dict[str, Any]]:
        """Initialize patterns for detecting different types of errors."""
        return {
            # Parameter validation errors
            "parameter_validation": {
                "patterns": [
                    r"Parameter validation failed for tool '([^']+)'",
                    r"Missing required parameter '([^']+)'",
                    r"ToolValidationError.*: ([^:]+)",
                    r"Field required \[type=missing.*\]",
                ],
                "severity": ErrorSeverity.CRITICAL,
                "description": "Tool parameter validation failed",
            },
            # Tool execution errors
            "tool_execution": {
                "patterns": [
                    r"Tool '([^']+)' execution failed: ([^\"]+)",
                    r"ToolExecutionError.*: ([^:]+)",
                    r"Tool call failed with error: ([^\"]+)",
                ],
                "severity": ErrorSeverity.ERROR,
                "description": "Tool execution failed",
            },
            # LLM service errors
            "llm_service": {
                "patterns": [
                    r"OpenAI API error: ([^\"]+)",
                    r"LLMServiceError.*: ([^:]+)",
                    r"Rate limit exceeded",
                    r"API key invalid",
                ],
                "severity": ErrorSeverity.CRITICAL,
                "description": "LLM service error",
            },
            # Memory management errors
            "memory_management": {
                "patterns": [
                    r"Conversation history should be managed \(got (\d+), expected ≤(\d+)\)",
                    r"Memory limit exceeded: ([^\"]+)",
                    r"Context window limit reached",
                ],
                "severity": ErrorSeverity.ERROR,
                "description": "Memory management issue",
            },
            # Schema validation errors
            "schema_validation": {
                "patterns": [
                    r"ValidationError.*: ([^\"]+)",
                    r"pydantic.*ValidationError: ([^\"]+)",
                    r"Input should be a valid ([^\"]+)",
                ],
                "severity": ErrorSeverity.ERROR,
                "description": "Schema validation error",
            },
            # Connection/Network errors
            "network_errors": {
                "patterns": [
                    r"Connection.*failed: ([^\"]+)",
                    r"Network.*error: ([^\"]+)",
                    r"Timeout.*exceeded: ([^\"]+)",
                ],
                "severity": ErrorSeverity.ERROR,
                "description": "Network/connection error",
            },
            # Assert failures
            "assertion_failures": {
                "patterns": [r"AssertionError: ([^\"]+)", r"assert.*failed: ([^\"]+)"],
                "severity": ErrorSeverity.CRITICAL,
                "description": "Assertion failed",
            },
        }

    def analyze_log_content(self, content: str) -> list[DetectedError]:
        """Analyze log content for errors."""
        errors = []

        for error_type, config in self.error_patterns.items():
            for pattern in config["patterns"]:
                matches = re.finditer(pattern, content, re.IGNORECASE | re.MULTILINE)
                for match in matches:
                    error = DetectedError(
                        error_type=error_type,
                        severity=config["severity"],
                        message=match.group(0),
                        context={"match_groups": match.groups()},
                        source="log_analysis",
                    )
                    errors.append(error)

        return errors

    def analyze_events(self, events: list[Any]) -> list[DetectedError]:
        """Analyze event stream for errors."""
        errors = []

        for event in events:
            # Check for error events
            if hasattr(event, "type") and event.type == "ERROR":
                error = DetectedError(
                    error_type="event_error",
                    severity=ErrorSeverity.ERROR,
                    message=str(event.content),
                    context={"event": event},
                    source="event_stream",
                )
                errors.append(error)

            # Check for tool validation errors in event content
            if hasattr(event, "content"):
                content_str = str(event.content)
                event_errors = self.analyze_log_content(content_str)
                for err in event_errors:
                    err.source = "event_content"
                    errors.append(err)

        return errors

    def analyze_exception(self, exception: Exception) -> DetectedError:
        """Analyze an exception for error details."""
        error_type = type(exception).__name__

        # Map exception types to our error categories
        error_mapping = {
            "ToolValidationError": "parameter_validation",
            "ToolExecutionError": "tool_execution",
            "ValidationError": "schema_validation",
            "AssertionError": "assertion_failures",
            "ConnectionError": "network_errors",
            "TimeoutError": "network_errors",
        }

        detected_type = error_mapping.get(error_type, "unknown_error")

        # Determine severity
        severity = ErrorSeverity.ERROR
        if error_type in ["ToolValidationError", "AssertionError"]:
            severity = ErrorSeverity.CRITICAL

        return DetectedError(
            error_type=detected_type,
            severity=severity,
            message=str(exception),
            context={"exception_type": error_type},
            source="exception_analysis",
        )

    def should_fail_test(self, errors: list[DetectedError]) -> bool:
        """Determine if test should fail based on detected errors."""
        return any(error.severity in [ErrorSeverity.CRITICAL, ErrorSeverity.ERROR] for error in errors)

    def get_failure_summary(self, errors: list[DetectedError]) -> str:
        """Generate a summary of failures for test reporting."""
        if not errors:
            return "No errors detected"

        critical_errors = [e for e in errors if e.severity == ErrorSeverity.CRITICAL]
        regular_errors = [e for e in errors if e.severity == ErrorSeverity.ERROR]
        warnings = [e for e in errors if e.severity == ErrorSeverity.WARNING]

        summary = []

        if critical_errors:
            summary.append(f"CRITICAL ERRORS ({len(critical_errors)}):")
            for error in critical_errors:
                summary.append(f"  - {error}")

        if regular_errors:
            summary.append(f"ERRORS ({len(regular_errors)}):")
            for error in regular_errors:
                summary.append(f"  - {error}")

        if warnings:
            summary.append(f"WARNINGS ({len(warnings)}):")
            for error in warnings:
                summary.append(f"  - {error}")

        return "\n".join(summary)


class Validator:
    """
    Validates test execution and ensures proper error handling.
    """

    def __init__(self):
        self.detector = ErrorDetector()

    def validate_test_execution(
        self,
        test_name: str,
        events: list[Any],
        logs: str = "",
        exceptions: list[Exception] = None,
    ) -> dict[str, Any]:
        """
        Validate test execution and return comprehensive results.

        Returns:
            Dict containing validation results, detected errors, and recommendations
        """
        all_errors = []

        # Analyze events
        event_errors = self.detector.analyze_events(events)
        all_errors.extend(event_errors)

        # Analyze logs
        if logs:
            log_errors = self.detector.analyze_log_content(logs)
            all_errors.extend(log_errors)

        # Analyze exceptions
        if exceptions:
            for exc in exceptions:
                error = self.detector.analyze_exception(exc)
                all_errors.append(error)

        should_fail = self.detector.should_fail_test(all_errors)

        return {
            "test_name": test_name,
            "should_fail": should_fail,
            "errors": all_errors,
            "error_count": len(all_errors),
            "critical_error_count": len([e for e in all_errors if e.severity == ErrorSeverity.CRITICAL]),
            "regular_error_count": len([e for e in all_errors if e.severity == ErrorSeverity.ERROR]),
            "warning_count": len([e for e in all_errors if e.severity == ErrorSeverity.WARNING]),
            "failure_summary": self.detector.get_failure_summary(all_errors),
            "passed": not should_fail,
        }

    def validate_tool_calls(self, events: list[Any]) -> list[DetectedError]:
        """Validate that tool calls in events were successful."""
        errors = []

        for event in events:
            if hasattr(event, "content"):
                content_str = str(event.content)

                # Check for tool call patterns
                if "tool_call" in content_str.lower():
                    # Look for validation errors
                    if "validation failed" in content_str.lower():
                        error = DetectedError(
                            error_type="tool_validation",
                            severity=ErrorSeverity.CRITICAL,
                            message="Tool call validation failed",
                            context={"event_content": content_str},
                            source="tool_call_validation",
                        )
                        errors.append(error)

                    # Look for missing parameters
                    if "missing required parameter" in content_str.lower():
                        error = DetectedError(
                            error_type="missing_parameters",
                            severity=ErrorSeverity.CRITICAL,
                            message="Tool call missing required parameters",
                            context={"event_content": content_str},
                            source="tool_call_validation",
                        )
                        errors.append(error)

        return errors


def test_error_detector_detects_parameter_validation_errors():
    detector = ErrorDetector()
    errors = detector.analyze_log_content("Parameter validation failed for tool 'calculator'")
    assert errors
    assert errors[0].error_type == "parameter_validation"
    assert errors[0].severity == ErrorSeverity.CRITICAL


def test_validator_marks_critical_errors_as_failures():
    validator = Validator()
    result = validator.validate_test_execution(
        test_name="critical_error_case",
        events=[],
        logs="AssertionError: expected value mismatch",
    )
    assert result["should_fail"] is True
    assert result["critical_error_count"] >= 1
