"""
Integration test for reasoning traces functionality.

Tests the new reasoning trace extraction and response fields added to /llm/chat endpoint.
"""

import json
import re
import time
from typing import Any

import pytest

# Mark all tests in this module
pytestmark = [
    pytest.mark.integration,
    pytest.mark.real_api,
    pytest.mark.slow,
    pytest.mark.streaming,
]
import requests

# Base URL for API calls
BASE_URL = "http://localhost:8000"

# Requires live server
pytestmark = pytest.mark.integration


def validate_reasoning_trace_accuracy(
    response_data: dict, expected_answer_elements: list, question_topic: str
) -> dict[str, Any]:
    """
    Validate the accuracy and quality of reasoning traces.

    Args:
        response_data: Complete API response including metadata.reasoning
        expected_answer_elements: Key elements that should appear in answer
        question_topic: The topic/domain of the question (e.g., "physics", "math")

    Returns:
        Dict with reasoning trace accuracy metrics
    """
    issues = []
    reasoning_quality = 0.0
    content_relevance = 0.0
    logical_coherence = 0.0

    # Extract reasoning content
    metadata = response_data.get("metadata", {})
    reasoning = metadata.get("reasoning", {})
    reasoning_content = reasoning.get("content", "")
    has_reasoning = reasoning.get("has_reasoning", False)

    # Basic validation - should have reasoning for reasoning-enabled requests
    if not has_reasoning and not reasoning_content:
        return {
            "overall_quality": "fail",
            "issues": ["No reasoning content found in response"],
            "reasoning_quality": 0.0,
            "content_relevance": 0.0,
            "logical_coherence": 0.0,
        }

    # Validate reasoning content quality
    if reasoning_content:
        # Check content relevance (should address the question)
        relevant_terms = set()
        content_lower = reasoning_content.lower()

        # Topic-specific relevance checks
        if question_topic == "physics":
            physics_terms = [
                "light",
                "wavelength",
                "scatter",
                "atmosphere",
                "blue",
                "rayleigh",
            ]
            relevant_terms.update(
                term for term in physics_terms if term in content_lower
            )
        elif question_topic == "math":
            math_terms = ["add", "plus", "sum", "equals", "total", "calculate"]
            relevant_terms.update(term for term in math_terms if term in content_lower)

        content_relevance = min(
            1.0, len(relevant_terms) / 3
        )  # At least 3 relevant terms

        # Check logical coherence (should have logical flow)
        logical_indicators = [
            "because",
            "therefore",
            "so",
            "thus",
            "due to",
            "as a result",
            "first",
            "then",
            "next",
            "finally",
            "step",
            "process",
        ]

        logical_count = sum(
            1 for indicator in logical_indicators if indicator in content_lower
        )
        logical_coherence = min(1.0, logical_count / 4)  # At least 4 logical indicators

        # Check reasoning quality (length, structure, completeness)
        word_count = len(reasoning_content.split())
        if word_count < 10:
            issues.append("Reasoning content too short")
            reasoning_quality = 0.3
        elif word_count < 50:
            reasoning_quality = 0.7
        else:
            reasoning_quality = 0.9

        # Check for structured reasoning (sentences, explanations)
        sentences = re.split(r"[.!?]+", reasoning_content.strip())
        sentences = [s.strip() for s in sentences if s.strip()]

        if len(sentences) < 2:
            issues.append("Reasoning lacks multiple explanatory sentences")
            reasoning_quality *= 0.5

        # Validate answer elements are present in final response
        final_content = response_data.get("content", "").lower()
        elements_found = sum(
            1
            for element in expected_answer_elements
            if element.lower() in final_content
        )

        if elements_found == 0:
            issues.append("Expected answer elements not found in final response")
            content_relevance *= 0.5

    # Overall assessment
    overall_score = (reasoning_quality + content_relevance + logical_coherence) / 3

    if overall_score >= 0.8 and len(issues) == 0:
        overall_quality = "excellent"
    elif overall_score >= 0.6 and len(issues) <= 1:
        overall_quality = "good"
    elif overall_score >= 0.4:
        overall_quality = "acceptable"
    else:
        overall_quality = "fail"

    return {
        "reasoning_quality": round(reasoning_quality, 3),
        "content_relevance": round(content_relevance, 3),
        "logical_coherence": round(logical_coherence, 3),
        "overall_accuracy": round(overall_score, 3),
        "overall_quality": overall_quality,
        "issues": issues,
        "reasoning_word_count": word_count if "word_count" in locals() else 0,
        "reasoning_sentences": len(sentences) if "sentences" in locals() else 0,
    }


def validate_reasoning_trace_structure(response_data: dict) -> dict[str, Any]:
    """
    Validate the structural integrity of reasoning trace metadata.

    Args:
        response_data: Complete API response

    Returns:
        Dict with structure validation metrics
    """
    issues = []
    structure_score = 1.0  # Start perfect, deduct for issues

    # Check required top-level fields
    required_fields = ["content", "model", "metadata"]
    for field in required_fields:
        if field not in response_data:
            issues.append(f"Missing required field: {field}")
            structure_score -= 0.3

    metadata = response_data.get("metadata", {})

    # Check reasoning structure
    if "reasoning" in metadata:
        reasoning = metadata["reasoning"]

        required_reasoning_fields = ["has_reasoning", "content"]
        for field in required_reasoning_fields:
            if field not in reasoning:
                issues.append(f"Missing reasoning field: {field}")
                structure_score -= 0.2

        # Validate field types
        if "has_reasoning" in reasoning:
            if not isinstance(reasoning["has_reasoning"], bool):
                issues.append("has_reasoning should be boolean")
                structure_score -= 0.1

        if "content" in reasoning:
            if reasoning["content"] is not None and not isinstance(
                reasoning["content"], str
            ):
                issues.append("reasoning.content should be string or null")
                structure_score -= 0.1
    else:
        issues.append("Missing reasoning metadata structure")
        structure_score -= 0.4

    # Final assessment
    if structure_score >= 0.9 and len(issues) == 0:
        overall_quality = "excellent"
    elif structure_score >= 0.7 and len(issues) <= 1:
        overall_quality = "good"
    elif structure_score >= 0.5:
        overall_quality = "acceptable"
    else:
        overall_quality = "fail"

    return {
        "structure_score": round(structure_score, 3),
        "overall_quality": overall_quality,
        "issues": issues,
        "fields_present": len([f for f in required_fields if f in response_data]),
        "reasoning_fields_present": len(
            [
                f
                for f in ["has_reasoning", "content"]
                if f in metadata.get("reasoning", {})
            ]
        ),
    }


class TestReasoningTraces:
    """Test reasoning trace extraction in /llm/chat endpoint."""

    @classmethod
    def setup_class(cls):
        """Wait for server to be ready."""
        max_retries = 30
        for i in range(max_retries):
            try:
                response = requests.get(f"{BASE_URL}/", timeout=5)
                if response.status_code == 200:
                    print("✅ Server is ready for reasoning traces test")
                    return
            except requests.exceptions.ConnectionError:
                pass

            if i < max_retries - 1:
                print(f"⏳ Waiting for server... ({i+1}/{max_retries})")
                time.sleep(2)

        raise Exception("❌ Server not available after waiting")

    def test_llm_chat_non_stream_with_reasoning_false(self):
        """Test non-streaming /llm/chat with include_reasoning=false (default behavior)."""
        body = {
            "prompt": "Say hello in one sentence",
            "model": "openai/gpt-4o-mini",  # Use a simple model
            "stream": False,
            "include_reasoning": False,  # Explicitly disable reasoning
            "max_tokens": 100,  # Keep it small for testing
        }

        response = requests.post(f"{BASE_URL}/llm/chat", json=body, timeout=30)
        assert response.status_code == 200

        data = response.json()

        # Validate core fields are present
        assert "content" in data
        assert "model" in data
        assert data["model"] == "openai/gpt-4o-mini"

        # Validate reasoning fields are NOT present when include_reasoning=false
        assert (
            "metadata" not in data or data.get("metadata", {}).get("reasoning") is None
        )
        assert "reasoning_trace" not in data or data.get("reasoning_trace") is None
        assert "reasoning_summary" not in data or data.get("reasoning_summary") is None
        assert "reasoning_blocks" not in data or data.get("reasoning_blocks") is None

        print(
            f"✅ Non-stream without reasoning: {len(data.get('content', ''))} chars content, no reasoning fields"
        )

    def test_llm_chat_non_stream_with_reasoning_true(self):
        """Test non-streaming /llm/chat with include_reasoning=true."""
        body = {
            "prompt": "Explain why the sky is blue in one sentence",
            "model": "openai/gpt-4o-mini",  # Use a simple model
            "stream": False,
            "include_reasoning": True,  # Enable reasoning extraction
            "max_tokens": 100,  # Keep it small for testing
        }

        response = requests.post(f"{BASE_URL}/llm/chat", json=body, timeout=30)
        assert response.status_code == 200

        data = response.json()

        # Validate core fields
        assert "content" in data
        assert "model" in data
        assert data["model"] == "openai/gpt-4o-mini"

        # Validate standardized metadata structure is present
        assert "metadata" in data  # Should be present when include_reasoning=true
        metadata = data.get("metadata", {})

        # Validate reasoning metadata structure (may have null values if model doesn't provide reasoning)
        if "reasoning" in metadata:
            reasoning = metadata["reasoning"]
            assert "has_reasoning" in reasoning
            assert "content" in reasoning

            # If reasoning is provided, validate structure
            if reasoning.get("content"):
                assert isinstance(reasoning["content"], str)
                print(
                    f"✅ Reasoning content found in metadata: {reasoning['content'][:50]}..."
                )

            print(
                f"✅ Reasoning metadata structure: has_reasoning={reasoning.get('has_reasoning')}"
            )

        # Legacy fields should only be present when there's actual reasoning content
        # For non-reasoning models like gpt-4o-mini, they may not be present
        # The standardized metadata.reasoning structure is the primary interface

        # COMPREHENSIVE ACCURACY VALIDATION
        # Validate reasoning trace structure
        structure_accuracy = validate_reasoning_trace_structure(data)

        print("📊 Reasoning Trace Structure:")
        print(f"   Structure Score: {structure_accuracy['structure_score']:.3f}")
        print(f"   Fields Present: {structure_accuracy['fields_present']}/3")
        print(
            f"   Reasoning Fields: {structure_accuracy['reasoning_fields_present']}/2"
        )
        print(f"   Overall Quality: {structure_accuracy['overall_quality'].upper()}")

        # Validate reasoning content accuracy
        trace_accuracy = validate_reasoning_trace_accuracy(
            response_data=data,
            expected_answer_elements=[
                "blue",
                "light",
                "sky",
            ],  # Should explain why sky is blue
            question_topic="physics",
        )

        print("📊 Reasoning Trace Accuracy:")
        print(f"   Reasoning Quality: {trace_accuracy['reasoning_quality']:.3f}")
        print(f"   Content Relevance: {trace_accuracy['content_relevance']:.3f}")
        print(f"   Logical Coherence: {trace_accuracy['logical_coherence']:.3f}")
        print(f"   Overall Quality: {trace_accuracy['overall_quality'].upper()}")

        if trace_accuracy.get("reasoning_word_count", 0) > 0:
            print(
                f"   Reasoning Length: {trace_accuracy['reasoning_word_count']} words, {trace_accuracy['reasoning_sentences']} sentences"
            )

        # STRICT ACCURACY REQUIREMENTS
        assert (
            structure_accuracy["structure_score"] >= 0.8
        ), f"Response structure incomplete: {structure_accuracy['structure_score']:.3f}"
        assert (
            trace_accuracy["content_relevance"] >= 0.4
        ), f"Reasoning not relevant to question: {trace_accuracy['content_relevance']:.3f}"
        assert (
            trace_accuracy["logical_coherence"] >= 0.3
        ), f"Reasoning lacks logical flow: {trace_accuracy['logical_coherence']:.3f}"

        # SUCCESS CRITERIA: Must pass all accuracy thresholds
        assert structure_accuracy["overall_quality"] in [
            "good",
            "excellent",
        ], f"Structure validation failed: {structure_accuracy['overall_quality']}"
        assert trace_accuracy["overall_quality"] in [
            "good",
            "excellent",
        ], f"Reasoning accuracy failed: {trace_accuracy['overall_quality']}"

        print(
            "✅ Non-stream with reasoning: response includes standardized metadata.reasoning structure"
        )

    def test_llm_chat_stream_with_reasoning_true(self):
        """Test streaming /llm/chat with include_reasoning=true for real-time reasoning deltas."""
        body = {
            "prompt": "Count to 3",
            "model": "openai/gpt-4o-mini",
            "stream": True,
            "include_reasoning": True,
            "max_tokens": 100,  # Keep it small for testing
        }

        headers = {"Accept": "text/event-stream"}
        response = requests.post(
            f"{BASE_URL}/llm/chat", json=body, headers=headers, stream=True, timeout=30
        )
        assert response.status_code == 200

        events_received = 0
        content_chunks = []
        reasoning_deltas_found = False

        for line in response.iter_lines(decode_unicode=True):
            if not line:
                continue

            # SSE format: "data: {json}" or "data: [DONE]"
            if not line.startswith("data: "):
                continue

            payload_str = line[6:].strip()
            if payload_str == "[DONE]":
                break

            try:
                event_data = json.loads(payload_str)
                events_received += 1

                # Validate basic event structure
                assert "model" in event_data
                assert "delta" in event_data
                assert "finish_reason" in event_data

                # Collect content chunks
                if event_data.get("delta"):
                    content_chunks.append(event_data["delta"])

                # Check for standardized reasoning metadata structure
                metadata = event_data.get("metadata", {})
                reasoning = metadata.get("reasoning", {})
                if reasoning.get("delta"):
                    reasoning_deltas_found = True
                    print(
                        f"✅ Found real-time reasoning in metadata: {reasoning.get('delta', '')[:50]}..."
                    )

                # Also check legacy fields for backward compatibility
                if "reasoning_delta" in event_data:
                    reasoning_deltas_found = True
                    print(
                        f"✅ Found legacy reasoning delta: {event_data.get('reasoning_delta', '')[:50]}..."
                    )

            except json.JSONDecodeError:
                continue

        assert events_received > 0, "Should receive at least one SSE event"
        assert len(content_chunks) > 0, "Should receive content delta chunks"

        # Note: reasoning_deltas_found may be False if the model doesn't provide reasoning
        # That's OK - the important thing is that the endpoint accepts the parameter and
        # the structure is ready for reasoning-capable models
        print(
            f"✅ Stream with reasoning: {events_received} events, {len(content_chunks)} content chunks"
        )
        if reasoning_deltas_found:
            print("✅ Real-time reasoning deltas were streamed with content")
        else:
            print(
                "ℹ️ No reasoning deltas provided by model (expected for non-reasoning models like gpt-4o-mini)"
            )
            print(
                "   Structure is ready for reasoning-capable models (gpt-5, o3, claude with thinking, etc.)"
            )

    def test_llm_chat_reasoning_parameters_accepted(self):
        """Test that new reasoning parameters are accepted without errors."""
        body = {
            "prompt": "Hello",
            "model": "openai/gpt-4o-mini",
            "stream": False,
            "include_reasoning": True,
            "reasoning_effort": "medium",
            "reasoning_budget_tokens": 1024,
            "max_tokens": 100,  # Keep it small for testing
        }

        response = requests.post(f"{BASE_URL}/llm/chat", json=body, timeout=30)
        assert response.status_code == 200

        data = response.json()
        assert "content" in data
        assert "model" in data

        print("✅ All new reasoning parameters accepted without errors")
