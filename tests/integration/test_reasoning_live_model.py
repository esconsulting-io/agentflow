import json
import os
import re
from typing import Any

import pytest

# Mark all tests in this module
pytestmark = [
    pytest.mark.integration,
    pytest.mark.real_api,
    pytest.mark.slow,
    pytest.mark.streaming,
]
from fastapi.testclient import TestClient

from main import app

REASONING_MODEL = os.getenv("REASONING_TEST_MODEL")  # e.g., "openai/o3"
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")


def validate_mathematical_reasoning_accuracy(
    full_response: str, expected_answer: str, problem: str
) -> dict[str, Any]:
    """
    Validate mathematical reasoning accuracy and process quality.

    Args:
        full_response: Complete reasoning + answer response
        expected_answer: Correct answer (e.g., "19" for 12+7)
        problem: Original problem statement

    Returns:
        Dict with reasoning accuracy metrics
    """
    issues = []
    reasoning_quality = 0.0
    answer_correctness = 0.0
    step_by_step_score = 0.0

    # Extract final answer (look for patterns like "19", "=19", "answer is 19")
    answer_patterns = [
        rf"\b{re.escape(expected_answer)}\b",
        rf"={expected_answer}\b",
        rf"answer.*{re.escape(expected_answer)}",
        rf"result.*{re.escape(expected_answer)}",
    ]

    found_correct_answer = any(
        re.search(pattern, full_response, re.IGNORECASE) for pattern in answer_patterns
    )

    if found_correct_answer:
        answer_correctness = 1.0
    else:
        issues.append(f"Correct answer '{expected_answer}' not found in response")
        answer_correctness = 0.0

    # Analyze reasoning steps for mathematical problems
    if "12 + 7" in problem or "12+7" in problem:
        # Check for step-by-step addition reasoning
        steps_found = []

        # Look for carrying or basic addition steps
        if re.search(r"1[02]\s*\+\s*7", full_response):  # Shows the addition
            steps_found.append("shows_addition")

        if re.search(r"10\s*\+\s*2", full_response) or re.search(
            r"carry|carrying", full_response
        ):
            steps_found.append("shows_carrying")

        if re.search(r"10\s*\+\s*9|17\s*\+\s*2", full_response):
            steps_found.append("intermediate_steps")

        step_by_step_score = len(steps_found) / 3  # Max 3 reasoning steps

        if step_by_step_score < 0.3:
            issues.append("Insufficient step-by-step mathematical reasoning")

    # Overall reasoning coherence
    reasoning_indicators = [
        "step",
        "first",
        "then",
        "so",
        "therefore",
        "because",
        "add",
        "plus",
        "sum",
        "equals",
        "total",
    ]

    reasoning_words = sum(
        1 for word in reasoning_indicators if word.lower() in full_response.lower()
    )
    reasoning_quality = min(1.0, reasoning_words / 5)  # At least 5 reasoning indicators

    # Final assessment
    overall_score = (answer_correctness + step_by_step_score + reasoning_quality) / 3

    if overall_score >= 0.8 and len(issues) == 0:
        overall_quality = "excellent"
    elif overall_score >= 0.6 and len(issues) <= 1:
        overall_quality = "good"
    elif overall_score >= 0.4:
        overall_quality = "acceptable"
    else:
        overall_quality = "fail"

    return {
        "answer_correctness": round(answer_correctness, 3),
        "step_by_step_score": round(step_by_step_score, 3),
        "reasoning_quality": round(reasoning_quality, 3),
        "overall_accuracy": round(overall_score, 3),
        "overall_quality": overall_quality,
        "issues": issues,
        "correct_answer_found": found_correct_answer,
    }


def validate_reasoning_process_quality(
    reasoning_deltas: list[str], final_answer: str
) -> dict[str, Any]:
    """
    Validate the quality of streaming reasoning deltas.

    Args:
        reasoning_deltas: List of reasoning text chunks from streaming
        final_answer: Final answer extracted from response

    Returns:
        Dict with reasoning process quality metrics
    """
    issues = []
    coherence_score = 0.0
    logical_progression = 0.0
    completeness_score = 0.0

    if not reasoning_deltas:
        return {
            "overall_quality": "fail",
            "issues": ["No reasoning deltas found"],
            "coherence_score": 0.0,
            "logical_progression": 0.0,
            "completeness_score": 0.0,
        }

    # Combine all reasoning text
    full_reasoning = " ".join(reasoning_deltas)

    # Check coherence (sentences flow logically)
    sentences = re.split(r"[.!?]+", full_reasoning.strip())
    sentences = [s.strip() for s in sentences if s.strip() and len(s) > 3]

    if len(sentences) >= 2:
        # Check for logical connectors between sentences
        connectors = ["so", "then", "therefore", "because", "and", "next", "first"]
        connector_count = sum(
            1 for conn in connectors if conn in full_reasoning.lower()
        )
        coherence_score = min(1.0, connector_count / len(sentences))
    else:
        issues.append("Insufficient reasoning sentences")

    # Check logical progression (builds toward answer)
    progression_indicators = ["let me", "first", "then", "so", "therefore", "finally"]
    progression_found = sum(
        1 for ind in progression_indicators if ind in full_reasoning.lower()
    )
    logical_progression = min(
        1.0, progression_found / 3
    )  # At least 3 progression indicators

    # Check completeness (reasoning leads to final answer)
    if final_answer and final_answer.strip():
        # Check if reasoning mentions key elements of the final answer
        answer_words = set(final_answer.lower().split())
        reasoning_words = set(full_reasoning.lower().split())
        overlap = len(answer_words.intersection(reasoning_words))
        completeness_score = min(1.0, overlap / max(1, len(answer_words)))
    else:
        issues.append("No final answer provided")

    # Final assessment
    overall_score = (coherence_score + logical_progression + completeness_score) / 3

    if overall_score >= 0.8 and len(issues) == 0:
        overall_quality = "excellent"
    elif overall_score >= 0.6 and len(issues) <= 1:
        overall_quality = "good"
    elif overall_score >= 0.4:
        overall_quality = "acceptable"
    else:
        overall_quality = "fail"

    return {
        "coherence_score": round(coherence_score, 3),
        "logical_progression": round(logical_progression, 3),
        "completeness_score": round(completeness_score, 3),
        "overall_accuracy": round(overall_score, 3),
        "overall_quality": overall_quality,
        "issues": issues,
        "reasoning_length": len(full_reasoning),
        "sentence_count": len(sentences),
    }


@pytest.mark.integration
@pytest.mark.skipif(
    not REASONING_MODEL or not OPENAI_API_KEY,
    reason="Reasoning model or API key not configured",
)
def test_live_reasoning_stream_deltas():
    with TestClient(app) as client:
        body = {
            "prompt": "Think step by step and then answer: What is 12 + 7?",
            "model": REASONING_MODEL,
            "stream": True,
            "include_reasoning": True,
            "reasoning_effort": "medium",
            "max_tokens": 64,
        }
        headers = {"Accept": "text/event-stream"}

        found_reasoning = False
        reasoning_deltas = []
        final_answer = ""
        full_response = ""

        with client.stream(
            "POST", "/llm/chat", json=body, headers=headers, timeout=60
        ) as resp:
            assert resp.status_code == 200
            for line in resp.iter_lines():
                if not line:
                    continue
                if isinstance(line, bytes):
                    line = line.decode()
                if not line.startswith("data: "):
                    continue
                payload_str = line[6:].strip()
                if payload_str == "[DONE]":
                    break
                try:
                    obj = json.loads(payload_str)
                except Exception:
                    continue

                # Collect content
                content = obj.get("content", "")
                if content:
                    full_response += content
                    final_answer = content  # Last content is the answer

                # Collect reasoning deltas
                reasoning_meta = (obj.get("metadata") or {}).get("reasoning") or {}
                if reasoning_meta.get("delta"):
                    # We received live reasoning text
                    assert isinstance(reasoning_meta["delta"], str)
                    assert reasoning_meta["delta"].strip() != ""
                    found_reasoning = True
                    reasoning_deltas.append(reasoning_meta["delta"])

        assert (
            found_reasoning
        ), "Expected live reasoning deltas from the reasoning-capable model"

        # COMPREHENSIVE ACCURACY VALIDATION
        print("\n📊 Reasoning Model Response Analysis:")
        print(f"   Full Response: {full_response[:200]}...")
        print(f"   Reasoning Deltas: {len(reasoning_deltas)} chunks")
        print(f"   Final Answer: '{final_answer}'")

        # Validate mathematical reasoning accuracy
        math_accuracy = validate_mathematical_reasoning_accuracy(
            full_response=full_response, expected_answer="19", problem="What is 12 + 7?"
        )

        print("📊 Mathematical Reasoning Accuracy:")
        print(f"   Answer Correctness: {math_accuracy['answer_correctness']:.3f}")
        print(f"   Step-by-Step Score: {math_accuracy['step_by_step_score']:.3f}")
        print(f"   Reasoning Quality: {math_accuracy['reasoning_quality']:.3f}")
        print(f"   Overall Quality: {math_accuracy['overall_quality'].upper()}")

        # Validate reasoning process quality
        process_accuracy = validate_reasoning_process_quality(
            reasoning_deltas=reasoning_deltas, final_answer=final_answer
        )

        print("📊 Reasoning Process Quality:")
        print(f"   Coherence Score: {process_accuracy['coherence_score']:.3f}")
        print(f"   Logical Progression: {process_accuracy['logical_progression']:.3f}")
        print(f"   Completeness Score: {process_accuracy['completeness_score']:.3f}")
        print(f"   Overall Quality: {process_accuracy['overall_quality'].upper()}")

        # STRICT ACCURACY REQUIREMENTS
        assert (
            math_accuracy["answer_correctness"] >= 0.9
        ), f"Answer must be correct for 12+7: {math_accuracy['answer_correctness']:.3f}"
        assert (
            math_accuracy["step_by_step_score"] >= 0.3
        ), f"Insufficient step-by-step reasoning: {math_accuracy['step_by_step_score']:.3f}"
        assert (
            process_accuracy["coherence_score"] >= 0.5
        ), f"Reasoning coherence too low: {process_accuracy['coherence_score']:.3f}"

        # SUCCESS CRITERIA: Must pass all accuracy thresholds
        assert math_accuracy["overall_quality"] in [
            "good",
            "excellent",
        ], f"Mathematical reasoning failed: {math_accuracy['overall_quality']}"
        assert process_accuracy["overall_quality"] in [
            "good",
            "excellent",
        ], f"Reasoning process failed: {process_accuracy['overall_quality']}"
