"""
High-impact unit tests for app/endpoints/ modules.

These tests target the endpoints with lowest coverage (16%) to maximize
coverage improvement impact. Focuses on testing endpoint logic without
requiring a running server.
"""

import pytest
from pydantic import ValidationError

# Mark all tests in this module as unit tests
pytestmark = [pytest.mark.unit, pytest.mark.smoke]

# Import endpoint modules to test - using correct imports
from app.endpoints.shared import (
    BaseAgentRequest,
    CapabilityRequest,
    SubAgentCallRequest,
    ToolCallRequest,
)
from framework.llm.model_registry import get_supported_model_ids, is_supported_model
from framework.utils.sse import safe_json_serialize


class TestSharedEndpoints:
    """Test shared endpoint functionality."""

    def test_base_agent_request_validation(self):
        """Test BaseAgentRequest model validation."""
        # Test valid request
        valid_request = BaseAgentRequest(
            message="Test message",
            conversation_id="conv-123",
            message_id="msg-456",
            stream=False,
            model_override="openai/gpt-5.2",
        )

        assert valid_request.message == "Test message"
        assert valid_request.conversation_id == "conv-123"
        assert valid_request.message_id == "msg-456"
        assert valid_request.stream is False
        assert valid_request.model_override == "openai/gpt-5.2"

    def test_tool_call_request_validation(self):
        """Test ToolCallRequest model validation."""
        # Test valid request
        valid_request = ToolCallRequest(
            arguments={"param1": "value1", "param2": 42},
            conversation_id="conv-123",
            message_id="msg-456",
            stream=True,
        )

        assert valid_request.arguments == {"param1": "value1", "param2": 42}
        assert valid_request.conversation_id == "conv-123"
        assert valid_request.stream is True

    def test_capability_request_validation(self):
        """Test CapabilityRequest model validation."""
        valid_request = CapabilityRequest(
            query="Test capability query",
            conversation_id="conv-123",
        )

        assert valid_request.query == "Test capability query"
        assert valid_request.conversation_id == "conv-123"

    def test_capability_request_rejects_removed_conversation_history(self):
        """Capability request no longer accepts client conversation_history."""
        with pytest.raises(ValidationError, match="conversation_history"):
            CapabilityRequest(
                query="Test capability query",
                conversation_history=[{"role": "user", "content": "Previous message"}],
            )

    def test_capability_request_rejects_blank_conversation_id(self):
        """Capability request rejects blank conversation_id values."""
        with pytest.raises(ValidationError, match="conversation_id"):
            CapabilityRequest(
                query="Test capability query",
                conversation_id="   ",
            )

    def test_base_agent_request_rejects_removed_conversation_history(self):
        """Chat request no longer accepts client conversation_history."""
        with pytest.raises(ValidationError, match="conversation_history"):
            BaseAgentRequest(
                message="Test message",
                conversation_id="conv-123",
                message_id="msg-456",
                conversation_history=[{"role": "user", "content": "removed-field"}],
            )

    def test_tool_call_request_rejects_removed_conversation_history(self):
        """Direct tool request no longer accepts client conversation_history."""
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

    def test_model_override_validation(self):
        """Test model override validation."""
        # Test valid model
        valid_request = BaseAgentRequest(
            message="Test",
            conversation_id="conv-123",
            message_id="msg-456",
            model_override="openai/gpt-5.2",
        )
        assert valid_request.model_override == "openai/gpt-5.2"

        # Test invalid model should raise validation error
        with pytest.raises(ValueError, match="Unsupported model"):
            BaseAgentRequest(
                message="Test",
                conversation_id="conv-123",
                message_id="msg-456",
                model_override="claude-3",  # Not supported
            )

    def test_image_detail_validation(self):
        """Test image detail validation."""
        valid_details = ["auto", "low", "high"]

        for detail in valid_details:
            request = BaseAgentRequest(
                message="Test",
                conversation_id="conv-123",
                message_id="msg-456",
                image_detail=detail,
            )
            assert request.image_detail == detail

        # Test invalid detail
        with pytest.raises(ValueError, match="Unsupported image_detail"):
            BaseAgentRequest(
                message="Test",
                conversation_id="conv-123",
                message_id="msg-456",
                image_detail="invalid",
            )

    def test_capability_overrides(self):
        """Test capability override fields."""
        request = BaseAgentRequest(
            message="Test message",
            conversation_id="conv-123",
            message_id="msg-456",
            enable_planning=True,
            enable_retrieval=False,
            enable_reflection=False,
        )

        assert request.enable_planning is True
        assert request.enable_retrieval is False
        assert request.enable_reflection is False


class TestSupportedModels:
    """Test model validation and supported-model listing."""

    def test_supported_model_enum_values(self):
        """Test that supported model listing has expected values."""
        supported_models = get_supported_model_ids()

        # Should have GPT-5 variants
        assert "openai/gpt-5" in supported_models
        assert "openai/gpt-5.2" in supported_models

        # Check that we have some models
        assert len(supported_models) > 0

    def test_model_validation_function(self):
        """Test model validation - checks MODEL_REGISTRY for valid models."""
        # Test valid models - these are from MODEL_REGISTRY
        valid_models = ["openai/gpt-5", "openai/gpt-5.2"]

        for model in valid_models:
            result = is_supported_model(model)
            assert result is True, f"Model {model} should be valid"

        # Test invalid model - should return False, not None
        result = is_supported_model("invalid-model-xyz-123")
        assert result is False, "Invalid model should return False"


class TestRequestModels:
    """Test comprehensive request model functionality."""

    def test_attachment_ids_field(self):
        """Test attachment_ids field functionality."""
        request = BaseAgentRequest(
            message="Process these files",
            conversation_id="conv-123",
            message_id="msg-456",
            attachment_ids=["file-1", "file-2", "file-3"],
        )

        assert request.attachment_ids == ["file-1", "file-2", "file-3"]
        assert len(request.attachment_ids) == 3

    def test_conversation_tracking_fields(self):
        """Test required conversation tracking fields."""
        request = BaseAgentRequest(
            message="Test",
            conversation_id="test-conversation-id",
            message_id="test-message-id",
        )

        assert request.conversation_id == "test-conversation-id"
        assert request.message_id == "test-message-id"

    def test_optional_call_id_field(self):
        """Test optional call_id field."""
        # Without call_id
        request1 = BaseAgentRequest(message="Test", conversation_id="conv-123", message_id="msg-456")
        assert request1.call_id is None

        # With call_id
        request2 = BaseAgentRequest(
            message="Test",
            conversation_id="conv-123",
            message_id="msg-456",
            call_id="custom-call-id",
        )
        assert request2.call_id == "custom-call-id"

    def test_llm_override_fields(self):
        """Test LLM configuration override fields."""
        request = BaseAgentRequest(
            message="Test",
            conversation_id="conv-123",
            message_id="msg-456",
            model_override="openai/gpt-5.2",
            temperature_override=0.7,
            max_turns=5,
        )

        assert request.model_override == "openai/gpt-5.2"
        assert request.temperature_override == 0.7
        assert request.max_turns == 5

    def test_execution_control_fields(self):
        """Test execution control fields."""
        # Test defaults
        request1 = BaseAgentRequest(message="Test", conversation_id="conv-123", message_id="msg-456")

        assert request1.stream is True  # Default
        assert request1.verbose is False  # Default

        # Test explicit values
        request2 = BaseAgentRequest(
            message="Test",
            conversation_id="conv-123",
            message_id="msg-456",
            stream=False,
            verbose=True,
        )

        assert request2.stream is False
        assert request2.verbose is True

    def test_capability_request_rejects_removed_history_schema_version(self):
        """Capability request no longer accepts history schema version."""
        with pytest.raises(ValidationError, match="history_schema_version"):
            CapabilityRequest(
                query="Test",
                history_schema_version="v1",  # type: ignore[arg-type]
            )


class TestEndpointSecurity:
    """Test endpoint security and validation."""

    def test_input_sanitization(self):
        """Test that inputs are properly handled."""
        # Test with potentially problematic input
        special_inputs = [
            "Normal message",
            "Message with émojis 🚀",
            "Message with <html>tags</html>",
            "Message with 'quotes' and \"double quotes\"",
            "Message\nwith\nnewlines",
            "Message with\ttabs",
        ]

        for special_input in special_inputs:
            request = BaseAgentRequest(message=special_input, conversation_id="conv-123", message_id="msg-456")
            assert request.message == special_input

    def test_field_length_handling(self):
        """Test handling of various field lengths."""
        # Test reasonable lengths
        normal_request = BaseAgentRequest(
            message="Normal length message",
            conversation_id="conv-123",
            message_id="msg-456",
        )
        assert len(normal_request.message) < 100

        # Test long message
        long_message = "Long message " * 500
        long_request = BaseAgentRequest(message=long_message, conversation_id="conv-123", message_id="msg-456")
        assert len(long_request.message) > 1000

    def test_required_field_validation(self):
        """Test that required fields are enforced."""
        # Test missing message
        with pytest.raises(ValueError):
            BaseAgentRequest(
                conversation_id="conv-123",
                message_id="msg-456",
                # Missing message
            )

        # Test missing conversation_id
        with pytest.raises(ValueError):
            BaseAgentRequest(
                message="Test",
                message_id="msg-456",
                # Missing conversation_id
            )

        # Test missing message_id
        with pytest.raises(ValueError):
            BaseAgentRequest(
                message="Test",
                conversation_id="conv-123",
                # Missing message_id
            )


class TestResponseModels:
    """Test response model functionality."""

    def test_agent_info_model(self):
        """Test AgentInfo response model."""
        from framework.models.agent_models import AgentInfo

        agent_info = AgentInfo(
            id="agent-123",
            name="TestAgent",
            description="A test agent",
            tool_count=5,
            sub_agent_count=2,
            capabilities={"planning": True, "retrieval": False},
        )

        assert agent_info.id == "agent-123"
        assert agent_info.name == "TestAgent"
        assert agent_info.tool_count == 5
        assert agent_info.sub_agent_count == 2
        assert agent_info.capabilities["planning"] is True

    def test_tool_info_model(self):
        """Test ToolInfo response model."""
        from app.endpoints.shared import ToolInfo

        tool_info = ToolInfo(
            id="tool-123",
            name="test_tool",
            description="A test tool",
            parameters={"param1": "string", "param2": "integer"},
            group="Test Group",
            tags=["test", "utility"],
        )

        assert tool_info.id == "tool-123"
        assert tool_info.name == "test_tool"
        assert tool_info.group == "Test Group"
        assert len(tool_info.tags) == 2

    def test_sub_agent_info_model(self):
        """Test SubAgentInfo response model."""
        from framework.models.agent_models import SubAgentInfo

        sub_agent_info = SubAgentInfo(
            id="sub-agent-123",
            name="TestSubAgent",
            description="A test sub-agent",
            tool_schema={"type": "object", "properties": {}},
        )

        assert sub_agent_info.id == "sub-agent-123"
        assert sub_agent_info.name == "TestSubAgent"
        assert "type" in sub_agent_info.tool_schema


class TestUtilityFunctions:
    """Test utility functions in shared module."""

    def test_sse_utilities_available(self):
        """Test that SSE utilities are properly imported."""
        # Test that SSE functions are available
        from framework.utils.sse import create_sse_response

        # These should be callable
        assert callable(create_sse_response)
        assert callable(safe_json_serialize)

    def test_json_serialization(self):
        """Test JSON serialization utilities."""
        # Test basic serialization
        test_data = {"key": "value", "number": 42}
        result = safe_json_serialize(test_data)

        # The function may return the object directly or as JSON string
        # Both are valid depending on implementation
        assert result is not None
        if isinstance(result, str):
            assert "key" in result
            assert "value" in result
        else:
            assert result == test_data

    def test_shared_module_exports(self):
        """Test that shared module exports expected classes."""
        from app.endpoints.shared import (
            BaseAgentRequest,
            CapabilityRequest,
            ToolCallRequest,
        )

        # These should be importable classes
        assert BaseAgentRequest is not None
        assert CapabilityRequest is not None
        assert ToolCallRequest is not None


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
