import json
import os
import re
import uuid
from typing import Any

import pytest

# Mark all tests in this module
pytestmark = [
    pytest.mark.api,
    pytest.mark.real_api,
    pytest.mark.slow,
    pytest.mark.streaming,
    pytest.mark.sub_agents,
]
import requests


def validate_llm_response_accuracy(
    response_text: str, expected_prompt: str, model_name: str
) -> dict[str, Any]:
    """
    Validate LLM response accuracy and quality.

    Args:
        response_text: The actual LLM response
        expected_prompt: What was asked of the LLM
        model_name: Which model generated the response

    Returns:
        Dict with accuracy metrics and validation results
    """
    if not response_text or not response_text.strip():
        return {
            "valid": False,
            "issues": ["Empty response"],
            "relevance_score": 0.0,
            "coherence_score": 0.0,
            "overall_quality": "fail",
        }

    issues = []
    relevance_score = 0.0
    coherence_score = 0.0

    # Check response length (should be substantial but not too long)
    response_length = len(response_text.strip())
    if response_length < 10:
        issues.append("Response too short")
        coherence_score -= 0.3
    elif response_length > 1000:
        issues.append("Response too long")
        coherence_score -= 0.1

    # Check for expected content based on prompt
    prompt_lower = expected_prompt.lower()
    response_lower = response_text.lower()

    if "hello" in prompt_lower and "sentence" in prompt_lower:
        # Expected: A greeting in one sentence
        if not any(
            greeting in response_lower
            for greeting in ["hello", "hi", "hey", "greetings"]
        ):
            issues.append("Missing greeting in response")
            relevance_score -= 0.5
        else:
            relevance_score += 0.8

        # Check it's approximately one sentence (1-3 sentences)
        sentences = re.split(r"[.!?]+", response_text.strip())
        sentences = [s.strip() for s in sentences if s.strip()]
        if len(sentences) > 3:
            issues.append("Too many sentences for 'one sentence' request")
            relevance_score -= 0.3
        elif len(sentences) == 1:
            relevance_score += 0.2

    # Check for common LLM issues
    if response_text.count(" ") < 5:  # Very few spaces
        issues.append("Response lacks proper spacing")
        coherence_score -= 0.2

    if any(
        phrase in response_lower
        for phrase in [
            "i cannot",
            "i'm sorry",
            "i apologize",
            "as an ai",
            "i don't have access",
        ]
    ):
        issues.append("Response contains unhelpful AI disclaimers")
        coherence_score -= 0.2

    # Check for repetition
    words = response_text.lower().split()
    if len(words) > 10:
        unique_words = set(words)
        repetition_ratio = len(unique_words) / len(words)
        if repetition_ratio < 0.6:
            issues.append("Excessive word repetition")
            coherence_score -= 0.3

    # Calculate overall quality
    base_score = (relevance_score + coherence_score + 1) / 2  # Normalize to 0-1

    if base_score >= 0.8 and len(issues) == 0:
        overall_quality = "excellent"
    elif base_score >= 0.6 and len(issues) <= 1:
        overall_quality = "good"
    elif base_score >= 0.4:
        overall_quality = "acceptable"
    else:
        overall_quality = "fail"

    return {
        "valid": len(issues) == 0,
        "issues": issues,
        "relevance_score": round(max(0, min(1, (relevance_score + 1) / 2)), 3),
        "coherence_score": round(max(0, min(1, (coherence_score + 1) / 2)), 3),
        "overall_quality": overall_quality,
        "response_length": response_length,
        "sentence_count": len(
            [s for s in re.split(r"[.!?]+", response_text.strip()) if s.strip()]
        ),
    }


@pytest.mark.integration
def test_live_sse_grok4_streaming():
    """Live SSE streaming test against running server on localhost:8000.
    - Requires server to be running and `XAI_API_KEY` set in server env.
    - Skips if server is not reachable or XAI key not present.
    """
    base_url = os.getenv("AGENTFLOW_BASE_URL", "http://localhost:8000")

    # Skip if server not running
    try:
        resp = requests.get(f"{base_url}/agents", timeout=3)
    except Exception:
        pytest.skip("AgentFlow server not running on localhost:8000")

    if resp.status_code != 200:
        pytest.skip(f"Server returned {resp.status_code} for /agents")

    agents = (
        resp.json()
        if resp.headers.get("content-type", "").startswith("application/json")
        else []
    )
    master = next((a for a in agents if a.get("name") == "MasterAgent"), None)
    if not master or not master.get("id"):
        pytest.skip("MasterAgent not registered on server")

    # Require XAI key to be set in environment (likely needed on server side)
    if not os.getenv("XAI_API_KEY"):
        pytest.skip("XAI_API_KEY not set in environment; skipping live Grok-4 test")

    payload = {
        "message": "Say hello in one sentence.",
        "stream": True,
        "verbose": False,
        "conversation_id": str(uuid.uuid4()),
        "message_id": str(uuid.uuid4()),
        "model_override": "xai/grok-4",
    }

    r = requests.post(f"{base_url}/agent/{master['id']}/chat", json=payload, timeout=60)

    assert r.status_code == 200, f"Unexpected status: {r.status_code} {r.text[:200]}"

    # Parse SSE payload
    lines = r.text.splitlines()
    data_lines = [line[6:] for line in lines if line.startswith("data: ")]

    # Should have at least one SSE event
    assert len(data_lines) > 0, "No SSE data lines received"

    # Extract the actual response content from SSE events
    response_content = ""
    for line in data_lines:
        try:
            event_data = json.loads(line)
            if isinstance(event_data, dict):
                # Extract content from various possible response formats
                if "content" in event_data:
                    response_content += event_data["content"]
                elif "text" in event_data:
                    response_content += event_data["text"]
                elif "message" in event_data:
                    response_content += event_data["message"]
        except json.JSONDecodeError:
            # If it's not JSON, treat as raw text
            response_content += line

    # COMPREHENSIVE ACCURACY VALIDATION
    expected_prompt = payload["message"]  # "Say hello in one sentence."
    model_name = payload["model_override"]  # "xai/grok-4"

    accuracy_metrics = validate_llm_response_accuracy(
        response_text=response_content,
        expected_prompt=expected_prompt,
        model_name=model_name,
    )

    print("📊 LLM Response Accuracy Metrics:")
    print(f"   Relevance Score: {accuracy_metrics['relevance_score']:.3f}")
    print(f"   Coherence Score: {accuracy_metrics['coherence_score']:.3f}")
    print(f"   Response Length: {accuracy_metrics['response_length']} chars")
    print(f"   Sentence Count: {accuracy_metrics['sentence_count']}")
    print(f"   Overall Quality: {accuracy_metrics['overall_quality'].upper()}")

    if accuracy_metrics["issues"]:
        print(f"   Issues: {', '.join(accuracy_metrics['issues'])}")

    # STRICT ACCURACY REQUIREMENTS
    assert (
        accuracy_metrics["relevance_score"] >= 0.7
    ), f"Response relevance too low: {accuracy_metrics['relevance_score']:.3f}"
    assert (
        accuracy_metrics["coherence_score"] >= 0.6
    ), f"Response coherence too low: {accuracy_metrics['coherence_score']:.3f}"
    assert accuracy_metrics[
        "valid"
    ], f"Response quality issues: {accuracy_metrics['issues']}"

    # SUCCESS CRITERIA: Must pass all accuracy thresholds
    assert accuracy_metrics["overall_quality"] in [
        "good",
        "excellent",
    ], f"LLM response quality failed: {accuracy_metrics['overall_quality']}"

    # Legacy validation: JSON parseable or non-empty text
    try:
        first = json.loads(data_lines[0])
        assert isinstance(first, (dict, list))
    except Exception:
        assert len(data_lines[0].strip()) > 0
