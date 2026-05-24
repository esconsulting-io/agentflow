"""
Unit tests for kwargs_utils functions.

Tests the utility functions used for building execution kwargs from requests,
especially focusing on LLM override functionality that was fixed.
"""

from pydantic import BaseModel
import pytest

from framework.utils.kwargs_utils import (
    build_execution_kwargs,
    build_llm_overrides,
    extract_client_continuation_ids,
)

# Mark all tests in this module
pytestmark = [pytest.mark.unit, pytest.mark.smoke]


class MockRequest(BaseModel):
    """Mock request model for testing."""

    message: str = "test message"
    conversation_id: str | None = "test-conv-1"
    message_id: str = "test-msg-1"
    model: str | None = None
    temperature: float | None = None
    stream: bool = True
    verbose: bool = False


class TestBuildLLMOverrides:
    """Test the build_llm_overrides function."""

    def test_no_overrides(self):
        """Test with no model or temperature overrides."""
        request = MockRequest()
        result = build_llm_overrides(request)

        assert result == {}

    def test_model_override_only(self):
        """Test with only model override."""
        request = MockRequest(model="gpt-4o-mini")
        result = build_llm_overrides(request)

        expected = {"model": "gpt-4o-mini"}
        assert result == expected

    def test_temperature_override_only(self):
        """Test with only temperature override."""
        request = MockRequest(temperature=0.8)
        result = build_llm_overrides(request)

        expected = {"temperature": 0.8}
        assert result == expected

    def test_both_overrides(self):
        """Test with both model and temperature overrides."""
        request = MockRequest(model="gpt-4o-mini", temperature=0.5)
        result = build_llm_overrides(request)

        expected = {"model": "gpt-4o-mini", "temperature": 0.5}
        assert result == expected

    def test_temperature_zero_override(self):
        """Test that temperature=0.0 is included (not treated as None)."""
        request = MockRequest(temperature=0.0)
        result = build_llm_overrides(request)

        expected = {"temperature": 0.0}
        assert result == expected

    def test_parameter_names_are_bare(self):
        """Override kwargs use bare LLM-config names (no _override suffix)."""
        request = MockRequest(model="gpt-4o", temperature=1.0)
        result = build_llm_overrides(request)

        assert result == {"model": "gpt-4o", "temperature": 1.0}

    def test_missing_attributes(self):
        """Test with a request that doesn't have override attributes."""

        class MinimalRequest(BaseModel):
            message: str = "test"

        request = MinimalRequest()
        result = build_llm_overrides(request)

        assert result == {}


class TestBuildExecutionKwargs:
    """Test the build_execution_kwargs function integration with LLM overrides."""

    def test_llm_overrides_included_by_default(self):
        """Test that LLM overrides are included by default."""
        request = MockRequest(model="gpt-4o-mini", temperature=0.7)
        result = build_execution_kwargs(request)

        # Should include the model and temperature overrides
        assert "model" in result
        assert "temperature" in result
        assert result["model"] == "gpt-4o-mini"
        assert result["temperature"] == 0.7

    def test_llm_overrides_excluded_when_disabled(self):
        """Test that LLM overrides can be excluded."""
        request = MockRequest(model="gpt-4o-mini", temperature=0.7)
        result = build_execution_kwargs(request, include_llm_overrides=False)

        # Should NOT include the model and temperature overrides
        assert "model" not in result
        assert "temperature" not in result

    def test_integration_with_other_fields(self):
        """Test that LLM overrides work alongside other execution kwargs."""
        request = MockRequest(model="gpt-4o", temperature=0.3)
        result = build_execution_kwargs(request)

        assert result["model"] == "gpt-4o"
        assert result["temperature"] == 0.3
        # IDs are no longer in the kwargs payload — endpoints resolve them
        # explicitly before invoking the runtime.
        assert "conversation_id" not in result
        assert "message_id" not in result
        assert "stream" not in result
        assert "verbose" not in result


class TestExtractClientContinuationIds:
    """Test client ID extraction and exact-contract invariants."""

    def test_preserves_exact_ids(self):
        request = MockRequest(conversation_id="test-conv-1", message_id="test-msg-1")
        conversation_id, message_id = extract_client_continuation_ids(request)

        assert conversation_id == "test-conv-1"
        assert message_id == "test-msg-1"

    def test_rejects_ids_with_surrounding_whitespace(self):
        request = MockRequest(conversation_id=" test-conv-1 ", message_id="test-msg-1")
        with pytest.raises(ValueError, match="conversation_id cannot include leading or trailing whitespace"):
            extract_client_continuation_ids(request)

        request = MockRequest(conversation_id="test-conv-1", message_id=" test-msg-1 ")
        with pytest.raises(ValueError, match="message_id cannot include leading or trailing whitespace"):
            extract_client_continuation_ids(request)

    def test_returns_none_when_conversation_id_omitted(self):
        request = MockRequest(conversation_id=None)
        conversation_id, message_id = extract_client_continuation_ids(request)

        assert conversation_id is None
        assert message_id == "test-msg-1"

    def test_rejects_blank_conversation_id(self):
        request = MockRequest(conversation_id="", message_id="test-msg-1")
        with pytest.raises(ValueError, match="conversation_id must be a non-empty string"):
            extract_client_continuation_ids(request)

    def test_rejects_blank_message_id(self):
        request = MockRequest(conversation_id=None, message_id="")
        with pytest.raises(ValueError, match="message_id is required"):
            extract_client_continuation_ids(request)

    def test_rejects_non_string_message_id(self):
        class BadRequest(BaseModel):
            conversation_id: str | None = None
            message_id: int = 123

        with pytest.raises(ValueError, match="message_id must be a string"):
            extract_client_continuation_ids(BadRequest())


def run_tests():
    """Run all tests manually without pytest."""
    print("🧪 Running kwargs_utils tests...")

    # Test BuildLLMOverrides
    print("\n📝 Testing build_llm_overrides...")
    test_class = TestBuildLLMOverrides()

    try:
        test_class.test_no_overrides()
        print("✅ test_no_overrides passed")
    except (RuntimeError, OSError, ValueError) as e:
        print(f"❌ test_no_overrides failed: {e}")

    try:
        test_class.test_model_override_only()
        print("✅ test_model_override_only passed")
    except (RuntimeError, OSError, ValueError) as e:
        print(f"❌ test_model_override_only failed: {e}")

    try:
        test_class.test_temperature_override_only()
        print("✅ test_temperature_override_only passed")
    except (RuntimeError, OSError, ValueError) as e:
        print(f"❌ test_temperature_override_only failed: {e}")

    try:
        test_class.test_both_overrides()
        print("✅ test_both_overrides passed")
    except (RuntimeError, OSError, ValueError) as e:
        print(f"❌ test_both_overrides failed: {e}")

    try:
        test_class.test_temperature_zero_override()
        print("✅ test_temperature_zero_override passed")
    except (RuntimeError, OSError, ValueError) as e:
        print(f"❌ test_temperature_zero_override failed: {e}")

    try:
        test_class.test_parameter_names_are_bare()
        print("✅ test_parameter_names_are_bare passed")
    except (RuntimeError, OSError, ValueError) as e:
        print(f"❌ test_parameter_names_are_bare failed: {e}")

    try:
        test_class.test_missing_attributes()
        print("✅ test_missing_attributes passed")
    except (RuntimeError, OSError, ValueError) as e:
        print(f"❌ test_missing_attributes failed: {e}")

    # Test BuildExecutionKwargs
    print("\n📝 Testing build_execution_kwargs...")
    exec_test_class = TestBuildExecutionKwargs()

    try:
        exec_test_class.test_llm_overrides_included_by_default()
        print("✅ test_llm_overrides_included_by_default passed")
    except (RuntimeError, OSError, ValueError) as e:
        print(f"❌ test_llm_overrides_included_by_default failed: {e}")

    try:
        exec_test_class.test_llm_overrides_excluded_when_disabled()
        print("✅ test_llm_overrides_excluded_when_disabled passed")
    except (RuntimeError, OSError, ValueError) as e:
        print(f"❌ test_llm_overrides_excluded_when_disabled failed: {e}")

    try:
        exec_test_class.test_integration_with_other_fields()
        print("✅ test_integration_with_other_fields passed")
    except (RuntimeError, OSError, ValueError) as e:
        print(f"❌ test_integration_with_other_fields failed: {e}")

    print("\n🎉 All tests completed!")


if __name__ == "__main__":
    run_tests()
