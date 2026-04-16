"""
Model Validation Tests

Tests for model validation: valid models accepted, invalid models rejected,
and error messages are helpful.
"""

from pydantic import ValidationError
import pytest

from app.endpoints.shared import BaseAgentRequest
from framework.llm.model_registry import get_supported_model_ids, is_supported_model

pytestmark = [
    pytest.mark.core,
    pytest.mark.flaky,
    pytest.mark.real_api,
    pytest.mark.slow,
]


class TestModelValidation:
    """Test model validation end-to-end."""

    def test_valid_openai_models_accepted(self):
        """Valid OpenAI models are accepted in both is_supported_model and BaseAgentRequest."""
        expected_models = [
            "openai/gpt-5",
            "openai/gpt-5.1",
            "openai/gpt-5.2",
            "openai/gpt-5-mini",
            "openai/gpt-5-nano",
        ]

        supported_models = get_supported_model_ids()

        for model in expected_models:
            assert model in supported_models
            assert is_supported_model(model)

            request = BaseAgentRequest(
                message="test",
                message_id="test_msg_id",
                conversation_id="test_conv_id",
                model_override=model,
            )
            assert request.model_override == model

    def test_invalid_models_rejected_with_helpful_error(self):
        """Invalid models are rejected and error message lists supported models."""
        invalid_models = [
            "claude-3-5-sonnet-20241022",
            "gpt-5",
            "invalid-model-123",
            "",
        ]

        for model in invalid_models:
            assert not is_supported_model(model)

        with pytest.raises(ValidationError) as exc_info:
            BaseAgentRequest(
                message="test",
                message_id="test_msg_id",
                conversation_id="test_conv_id",
                model_override="claude-3-5-sonnet-20241022",
            )

        error_message = str(exc_info.value)
        assert "Unsupported model" in error_message
        assert "Supported models are:" in error_message
        assert "openai/gpt-5.2" in error_message

    def test_edge_cases_rejected(self):
        """Empty string, whitespace, wrong case, and similar-but-wrong models are rejected."""
        edge_cases = [
            "",
            "   ",
            "GPT-4O",
            "gpt-4o-mini-turbo",
        ]

        for model in edge_cases:
            with pytest.raises(ValidationError):
                BaseAgentRequest(
                    message="test",
                    message_id="test_msg_id",
                    conversation_id="test_conv_id",
                    model_override=model,
                )
