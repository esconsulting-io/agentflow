#!/usr/bin/env python3
"""
Model Validation Tests

Tests for model validation functionality including:
1. SupportedModel enum validation
2. BaseAgentRequest model validation
3. Error message validation
4. Edge cases and boundary conditions

This ensures that only supported OpenAI models are accepted and that
Claude/Anthropic models are properly rejected since the backend only
supports OpenAI services.
"""

import os
import sys

import pytest

# Mark all tests in this module
pytestmark = [
    pytest.mark.core,
    pytest.mark.flaky,
    pytest.mark.real_api,
    pytest.mark.slow,
]
from pydantic import ValidationError

# Add parent directory to path for imports
current_dir = os.path.dirname(os.path.abspath(__file__))
parent_dir = os.path.dirname(os.path.dirname(current_dir))
if parent_dir not in sys.path:
    sys.path.insert(0, parent_dir)

from app.endpoints.shared import BaseAgentRequest
from framework.models.enums import SupportedModel


class TestSupportedModelEnum:
    """Test the SupportedModel enum functionality."""

    def test_valid_openai_models(self):
        """Test that all expected OpenAI models are supported."""
        expected_models = [
            "openai/gpt-4o",
            "openai/gpt-4o-mini",
            "openai/o3",
            "openai/o4-mini",
            "openai/gpt-4.1",
            "openai/gpt-4.1-mini",
            "openai/gpt-4.1-nano",
            "openai/gpt-4.5-preview",
        ]

        supported_models = SupportedModel.get_supported_models()

        for model in expected_models:
            assert (
                model in supported_models
            ), f"Expected model '{model}' not in supported models"
            assert SupportedModel.is_valid(model), f"Model '{model}' should be valid"

    def test_invalid_claude_models_rejected(self):
        """Test that invalid Claude model names (without provider prefixes) are properly rejected."""
        invalid_claude_models = [
            "claude-3-5-sonnet-20241022",  # Missing provider prefix
            "claude-3-opus",  # Missing provider prefix
            "claude-3-sonnet",  # Missing provider prefix
            "claude-3-haiku",  # Missing provider prefix
            "claude-4",  # Non-existent model
            "anthropic/claude-4",  # Non-existent model with prefix
        ]

        for model in invalid_claude_models:
            assert not SupportedModel.is_valid(
                model
            ), f"Invalid Claude model '{model}' should be rejected"

    def test_invalid_models_rejected(self):
        """Test that completely invalid model names are rejected."""
        invalid_models = [
            "invalid-model-123",
            "gpt-5",
            "chatgpt",
            "llama-2",
            "gemini-pro",
            "",
            None,
            "random-string",
        ]

        for model in invalid_models:
            if model is not None:  # Skip None for is_valid check
                assert not SupportedModel.is_valid(
                    model
                ), f"Invalid model '{model}' should be rejected"

    def test_enum_values_access(self):
        """Test direct enum value access."""
        assert SupportedModel.OPENAI_GPT_4O.value == "openai/gpt-4o"
        assert SupportedModel.OPENAI_GPT_4O_MINI.value == "openai/gpt-4o-mini"
        assert SupportedModel.OPENAI_O3.value == "openai/o3"
        assert SupportedModel.OPENAI_O4_MINI.value == "openai/o4-mini"

    def test_get_supported_models_returns_list(self):
        """Test that get_supported_models returns proper list."""
        models = SupportedModel.get_supported_models()
        assert isinstance(models, list)
        assert len(models) > 0
        assert all(isinstance(model, str) for model in models)


class TestBaseAgentRequestValidation:
    """Test BaseAgentRequest model validation."""

    def test_valid_openai_model_accepted(self):
        """Test that valid OpenAI models are accepted in BaseAgentRequest."""
        valid_models = [
            "openai/gpt-4o",
            "openai/gpt-4o-mini",
            "openai/o3",
            "openai/gpt-4.1",
        ]

        for model in valid_models:
            request = BaseAgentRequest(
                message="test message",
                message_id="test_msg_id",
                conversation_id="test_conv_id",
                model_override=model,
            )
            assert request.model_override == model

    def test_invalid_claude_model_rejected_in_base_agent_request(self):
        """Test that invalid Claude models are rejected in BaseAgentRequest."""
        invalid_claude_models = [
            "claude-3-5-sonnet-20241022",
            "claude-3-opus",
            "claude-4",
            "anthropic/claude-4",
        ]

        for model in invalid_claude_models:
            with pytest.raises(ValidationError) as exc_info:
                BaseAgentRequest(
                    message="test message",
                    message_id="test_msg_id",
                    conversation_id="test_conv_id",
                    model_override=model,
                )

            error_message = str(exc_info.value)
            assert "Unsupported model" in error_message
            assert "Supported models are:" in error_message


class TestModelValidationErrorMessages:
    """Test that error messages are helpful and complete."""

    def test_error_message_contains_supported_models_list(self):
        """Test that error messages include the complete list of supported models."""
        with pytest.raises(ValidationError) as exc_info:
            BaseAgentRequest(
                message="test",
                message_id="test_msg_id",
                conversation_id="test_conv_id",
                model_override="invalid-model",
            )

        error_message = str(exc_info.value)

        # Check that all supported models are mentioned in error
        supported_models = SupportedModel.get_supported_models()
        for model in supported_models:
            assert (
                model in error_message
            ), f"Supported model '{model}' not in error message"

    def test_error_message_format(self):
        """Test that error messages follow expected format."""
        with pytest.raises(ValidationError) as exc_info:
            BaseAgentRequest(
                message="test",
                message_id="test_msg_id",
                conversation_id="test_conv_id",
                model_override="claude-3-5-sonnet-20241022",
            )

        error_message = str(exc_info.value)

        # Check error message components
        assert "Unsupported model 'claude-3-5-sonnet-20241022'" in error_message
        assert "Supported models are:" in error_message
        assert (
            "openai/gpt-4o" in error_message
        )  # Should contain at least one valid model


class TestModelValidationEdgeCases:
    """Test edge cases and boundary conditions."""

    def test_empty_string_model_rejected(self):
        """Test that empty string model is rejected."""
        with pytest.raises(ValidationError):
            BaseAgentRequest(
                message="test",
                message_id="test_msg_id",
                conversation_id="test_conv_id",
                model_override="",
            )

    def test_whitespace_model_rejected(self):
        """Test that whitespace-only model is rejected."""
        with pytest.raises(ValidationError):
            BaseAgentRequest(
                message="test",
                message_id="test_msg_id",
                conversation_id="test_conv_id",
                model_override="   ",
            )

    def test_case_sensitive_validation(self):
        """Test that model validation is case-sensitive."""
        with pytest.raises(ValidationError):
            BaseAgentRequest(
                message="test",
                message_id="test_msg_id",
                conversation_id="test_conv_id",
                model_override="GPT-4O",  # Wrong case
            )

    def test_similar_but_invalid_models(self):
        """Test models that are similar to valid ones but not exact."""
        similar_invalid = [
            "gpt-4o-mini-turbo",  # Extra suffix
            "gpt-4o-v2",  # Version suffix
            "o3-preview",  # Extra suffix
            "gpt-4.1-preview",  # Different from gpt-4.5-preview
        ]

        for model in similar_invalid:
            with pytest.raises(ValidationError):
                BaseAgentRequest(
                    message="test",
                    message_id="test_msg_id",
                    conversation_id="test_conv_id",
                    model_override=model,
                )


if __name__ == "__main__":
    print("🧪 Running Model Validation Tests")
    print("=" * 50)

    # Run tests with pytest
    import subprocess
    import sys

    result = subprocess.run(
        [sys.executable, "-m", "pytest", __file__, "-v", "--tb=short", "--no-header"],
        capture_output=True,
        text=True,
    )

    print(result.stdout)
    if result.stderr:
        print("STDERR:")
        print(result.stderr)

    sys.exit(result.returncode)
