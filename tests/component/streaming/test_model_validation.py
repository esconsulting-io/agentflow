"""
Model Validation Tests

Tests for model validation: valid models accepted, invalid models rejected,
and error messages are helpful.
"""

from pydantic import ValidationError
import pytest

from app.endpoints.shared import BaseAgentRequest
from framework.llm.model_registry import (
    get_supported_model_ids,
    is_supported_model,
)

pytestmark = [
    pytest.mark.core,
    pytest.mark.mock_only,
]


class TestModelValidation:
    """Test model validation end-to-end."""

    def test_agent_request_enforces_the_32k_message_limit(self):
        message = "x" * 32_000
        request = BaseAgentRequest(message=message, message_id="large-message")
        assert request.message == message

        with pytest.raises(ValidationError) as rejected:
            BaseAgentRequest(message=f"{message}x", message_id="oversized-message")
        assert [(error["loc"], error["type"]) for error in rejected.value.errors()] == [
            (("message",), "string_too_long")
        ]

    def test_valid_openai_models_accepted(self):
        """Every advertised OpenAI model is accepted by both is_supported_model and BaseAgentRequest."""
        supported_models = get_supported_model_ids()
        openai_models = [m for m in supported_models if m.startswith("openai/")]
        assert openai_models, "model registry should advertise at least one OpenAI model"

        for model in openai_models:
            assert is_supported_model(model)

            request = BaseAgentRequest(
                message="test",
                message_id="test_msg_id",
                conversation_id="test_conv_id",
                model=model,
            )
            assert request.model == model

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
                model="claude-3-5-sonnet-20241022",
            )

        error_message = str(exc_info.value)
        assert "Unsupported model" in error_message
        assert "Supported models:" in error_message
        # Error message should list at least one currently-supported model.
        supported = get_supported_model_ids()
        assert supported
        assert supported[0] in error_message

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
                    model=model,
                )
