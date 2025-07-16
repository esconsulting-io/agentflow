#!/usr/bin/env python3
"""
Model Validation Tests

Tests for model validation functionality including:
1. SupportedModel enum validation
2. AgentRequest model validation
3. BaseAgentRequest model validation
4. Error message validation
5. Edge cases and boundary conditions

This ensures that only supported OpenAI models are accepted and that
Claude/Anthropic models are properly rejected since the backend only
supports OpenAI services.
"""

import pytest
import sys
import os
from typing import List, Dict, Any
from pydantic import ValidationError

# Add parent directory to path for imports
current_dir = os.path.dirname(os.path.abspath(__file__))
parent_dir = os.path.dirname(os.path.dirname(current_dir))
if parent_dir not in sys.path:
    sys.path.insert(0, parent_dir)

from framework.models.enums import SupportedModel
from framework.models.core_models import AgentRequest
from app.endpoints.shared import BaseAgentRequest


class TestSupportedModelEnum:
    """Test the SupportedModel enum functionality."""

    def test_valid_openai_models(self):
        """Test that all expected OpenAI models are supported."""
        expected_models = [
            "gpt-4o",
            "gpt-4o-mini", 
            "o3",
            "o4-mini",
            "gpt-4.1",
            "gpt-4.1-mini",
            "gpt-4.1-nano",
            "gpt-4.5-preview"
        ]
        
        supported_models = SupportedModel.get_supported_models()
        
        for model in expected_models:
            assert model in supported_models, f"Expected model '{model}' not in supported models"
            assert SupportedModel.is_valid(model), f"Model '{model}' should be valid"

    def test_claude_models_rejected(self):
        """Test that Claude/Anthropic models are properly rejected."""
        claude_models = [
            "claude-3-5-sonnet-20241022",
            "claude-3-5-haiku-20241022",
            "claude-3-opus",
            "claude-3-sonnet",
            "claude-3-haiku"
        ]
        
        for model in claude_models:
            assert not SupportedModel.is_valid(model), f"Claude model '{model}' should be rejected"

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
            "random-string"
        ]
        
        for model in invalid_models:
            if model is not None:  # Skip None for is_valid check
                assert not SupportedModel.is_valid(model), f"Invalid model '{model}' should be rejected"

    def test_enum_values_access(self):
        """Test direct enum value access."""
        assert SupportedModel.GPT_4O.value == "gpt-4o"
        assert SupportedModel.GPT_4O_MINI.value == "gpt-4o-mini"
        assert SupportedModel.O3.value == "o3"
        assert SupportedModel.O4_MINI.value == "o4-mini"

    def test_get_supported_models_returns_list(self):
        """Test that get_supported_models returns proper list."""
        models = SupportedModel.get_supported_models()
        assert isinstance(models, list)
        assert len(models) > 0
        assert all(isinstance(model, str) for model in models)


class TestAgentRequestValidation:
    """Test AgentRequest model validation."""

    def test_valid_openai_model_accepted(self):
        """Test that valid OpenAI models are accepted in AgentRequest."""
        valid_models = ["gpt-4o", "gpt-4o-mini", "o3", "o4-mini"]
        
        for model in valid_models:
            request = AgentRequest(
                message="test message",
                message_id="test_msg_id",
                conversation_id="test_conv_id",
                model_override=model
            )
            assert request.model_override == model

    def test_claude_model_rejected_in_agent_request(self):
        """Test that Claude models are rejected in AgentRequest."""
        claude_models = ["claude-3-5-sonnet-20241022", "claude-3-5-haiku-20241022"]
        
        for model in claude_models:
            with pytest.raises(ValidationError) as exc_info:
                AgentRequest(
                    message="test message",
                    message_id="test_msg_id", 
                    conversation_id="test_conv_id",
                    model_override=model
                )
            
            error_message = str(exc_info.value)
            assert "Unsupported model" in error_message
            assert model in error_message
            assert "Supported models are:" in error_message

    def test_invalid_model_rejected_in_agent_request(self):
        """Test that invalid models are rejected in AgentRequest."""
        invalid_models = ["invalid-model-123", "gpt-5", "random-string"]
        
        for model in invalid_models:
            with pytest.raises(ValidationError) as exc_info:
                AgentRequest(
                    message="test message",
                    message_id="test_msg_id",
                    conversation_id="test_conv_id", 
                    model_override=model
                )
            
            error_message = str(exc_info.value)
            assert "Unsupported model" in error_message
            assert model in error_message

    def test_none_model_override_accepted(self):
        """Test that None model_override is accepted (means use default)."""
        request = AgentRequest(
            message="test message",
            message_id="test_msg_id",
            conversation_id="test_conv_id",
            model_override=None
        )
        assert request.model_override is None

    def test_missing_model_override_accepted(self):
        """Test that missing model_override field is accepted.""" 
        request = AgentRequest(
            message="test message",
            message_id="test_msg_id",
            conversation_id="test_conv_id"
        )
        assert request.model_override is None


class TestBaseAgentRequestValidation:
    """Test BaseAgentRequest model validation."""

    def test_valid_openai_model_accepted(self):
        """Test that valid OpenAI models are accepted in BaseAgentRequest."""
        valid_models = ["gpt-4o", "gpt-4o-mini", "o3", "gpt-4.1"]
        
        for model in valid_models:
            request = BaseAgentRequest(
                message="test message",
                message_id="test_msg_id",
                conversation_id="test_conv_id",
                model_override=model
            )
            assert request.model_override == model

    def test_claude_model_rejected_in_base_agent_request(self):
        """Test that Claude models are rejected in BaseAgentRequest."""
        claude_models = ["claude-3-5-sonnet-20241022", "claude-3-opus"]
        
        for model in claude_models:
            with pytest.raises(ValidationError) as exc_info:
                BaseAgentRequest(
                    message="test message",
                    message_id="test_msg_id",
                    conversation_id="test_conv_id",
                    model_override=model
                )
            
            error_message = str(exc_info.value)
            assert "Unsupported model" in error_message
            assert "Supported models are:" in error_message


class TestModelValidationErrorMessages:
    """Test that error messages are helpful and complete."""

    def test_error_message_contains_supported_models_list(self):
        """Test that error messages include the complete list of supported models."""
        with pytest.raises(ValidationError) as exc_info:
            AgentRequest(
                message="test",
                message_id="test_msg_id",
                conversation_id="test_conv_id",
                model_override="invalid-model"
            )
        
        error_message = str(exc_info.value)
        
        # Check that all supported models are mentioned in error
        supported_models = SupportedModel.get_supported_models()
        for model in supported_models:
            assert model in error_message, f"Supported model '{model}' not in error message"

    def test_error_message_format(self):
        """Test that error messages follow expected format."""
        with pytest.raises(ValidationError) as exc_info:
            AgentRequest(
                message="test",
                message_id="test_msg_id", 
                conversation_id="test_conv_id",
                model_override="claude-3-5-sonnet-20241022"
            )
        
        error_message = str(exc_info.value)
        
        # Check error message components
        assert "Unsupported model 'claude-3-5-sonnet-20241022'" in error_message
        assert "Supported models are:" in error_message
        assert "gpt-4o" in error_message  # Should contain at least one valid model


class TestModelValidationEdgeCases:
    """Test edge cases and boundary conditions."""

    def test_empty_string_model_rejected(self):
        """Test that empty string model is rejected."""
        with pytest.raises(ValidationError):
            AgentRequest(
                message="test",
                message_id="test_msg_id",
                conversation_id="test_conv_id",
                model_override=""
            )

    def test_whitespace_model_rejected(self):
        """Test that whitespace-only model is rejected."""
        with pytest.raises(ValidationError):
            AgentRequest(
                message="test",
                message_id="test_msg_id",
                conversation_id="test_conv_id",
                model_override="   "
            )

    def test_case_sensitive_validation(self):
        """Test that model validation is case-sensitive."""
        with pytest.raises(ValidationError):
            AgentRequest(
                message="test",
                message_id="test_msg_id",
                conversation_id="test_conv_id",
                model_override="GPT-4O"  # Wrong case
            )

    def test_similar_but_invalid_models(self):
        """Test models that are similar to valid ones but not exact."""
        similar_invalid = [
            "gpt-4o-mini-turbo",  # Extra suffix
            "gpt-4o-v2",         # Version suffix  
            "o3-preview",        # Extra suffix
            "gpt-4.1-preview"    # Different from gpt-4.5-preview
        ]
        
        for model in similar_invalid:
            with pytest.raises(ValidationError):
                AgentRequest(
                    message="test", 
                    message_id="test_msg_id",
                    conversation_id="test_conv_id",
                    model_override=model
                )


if __name__ == "__main__":
    print("🧪 Running Model Validation Tests")
    print("=" * 50)
    
    # Run tests with pytest
    import subprocess
    import sys
    
    result = subprocess.run([
        sys.executable, "-m", "pytest", __file__, "-v", 
        "--tb=short", "--no-header"
    ], capture_output=True, text=True)
    
    print(result.stdout)
    if result.stderr:
        print("STDERR:")
        print(result.stderr)
    
    sys.exit(result.returncode) 