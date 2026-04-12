"""
Unit tests for app/endpoints/ request validation.

Focuses on real validation behavior: rejected fields, model override
validation, and required field enforcement.
"""

import pytest
from pydantic import ValidationError

from app.endpoints.shared import (
    BaseAgentRequest,
    CapabilityRequest,
    SubAgentCallRequest,
    ToolCallRequest,
)
from framework.llm.model_registry import get_supported_model_ids, is_supported_model

pytestmark = [pytest.mark.unit, pytest.mark.smoke]


class TestRemovedFieldsRejected:
    """Verify that removed fields raise ValidationError."""

    def test_conversation_history_rejected_on_all_request_types(self):
        """conversation_history is removed from all request models."""
        with pytest.raises(ValidationError, match="conversation_history"):
            CapabilityRequest(
                query="Test capability query",
                conversation_history=[{"role": "user", "content": "Previous message"}],
            )

        with pytest.raises(ValidationError, match="conversation_history"):
            BaseAgentRequest(
                message="Test message",
                conversation_id="conv-123",
                message_id="msg-456",
                conversation_history=[{"role": "user", "content": "removed-field"}],
            )

        with pytest.raises(ValidationError, match="conversation_history"):
            ToolCallRequest(
                arguments={"x": 1},
                conversation_id="conv-123",
                message_id="msg-456",
                conversation_history=[{"role": "user", "content": "removed-field"}],
            )

    def test_sub_agent_request_rejects_removed_reset_conversation_history(self):
        """Sub-agent request no longer accepts reset_conversation_history."""
        with pytest.raises(ValidationError, match="reset_conversation_history"):
            SubAgentCallRequest(
                message="Run sub-agent",
                conversation_id="conv-123",
                message_id="msg-456",
                reset_conversation_history=True,
            )


class TestModelOverrideValidation:
    """Test model override and image_detail validation."""

    def test_valid_model_accepted_invalid_rejected(self):
        """Valid models pass; unsupported models raise ValueError."""
        valid_request = BaseAgentRequest(
            message="Test",
            conversation_id="conv-123",
            message_id="msg-456",
            model_override="openai/gpt-5.4-mini",
        )
        assert valid_request.model_override == "openai/gpt-5.4-mini"

        with pytest.raises(ValueError, match="Unsupported model"):
            BaseAgentRequest(
                message="Test",
                conversation_id="conv-123",
                message_id="msg-456",
                model_override="claude-3",
            )

    def test_image_detail_validation(self):
        """Valid image_detail values accepted; invalid rejected."""
        for detail in ("auto", "low", "high"):
            request = BaseAgentRequest(
                message="Test",
                conversation_id="conv-123",
                message_id="msg-456",
                image_detail=detail,
            )
            assert request.image_detail == detail

        with pytest.raises(ValueError, match="Unsupported image_detail"):
            BaseAgentRequest(
                message="Test",
                conversation_id="conv-123",
                message_id="msg-456",
                image_detail="invalid",
            )


class TestSupportedModels:
    """Test model validation and supported-model listing."""

    def test_supported_and_unsupported_models(self):
        """Known models return True; unknown models return False."""
        supported_models = get_supported_model_ids()

        assert "openai/gpt-5.4" in supported_models
        assert "openai/gpt-5.4-mini" in supported_models
        assert len(supported_models) > 0
        assert all(isinstance(m, str) for m in supported_models)

        assert is_supported_model("openai/gpt-5.4") is True
        assert is_supported_model("invalid-model-xyz-123") is False


class TestRequiredFieldValidation:
    """Test that required fields are enforced."""

    def test_missing_required_fields_raises(self):
        """Missing message, conversation_id, or message_id raises ValueError."""
        with pytest.raises(ValueError):
            BaseAgentRequest(conversation_id="conv-123", message_id="msg-456")

        with pytest.raises(ValueError):
            BaseAgentRequest(message="Test", message_id="msg-456")

        with pytest.raises(ValueError):
            BaseAgentRequest(message="Test", conversation_id="conv-123")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
