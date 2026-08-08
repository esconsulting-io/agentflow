from __future__ import annotations

import pytest

from scripts.eval.provider_unavailable import (
    collect_provider_unavailable_messages,
    detect_provider_unavailable,
    normalize_verdict,
)

pytestmark = [pytest.mark.unit]


def test_detect_provider_unavailable_when_reasonable_tool_hit_quota() -> None:
    trace_entry = {
        "events": [
            {
                "type": "error",
                "content": {
                    "error_message": (
                        'Perplexity credentials were rejected: {"error":{"message":"You exceeded your current quota"}}'
                    )
                },
            }
        ]
    }

    scores = detect_provider_unavailable(
        expected_tools=["ResearchAgent", "search_web"],
        actual_tool_log=["ResearchAgent", "search_web"],
        trace_entry=trace_entry,
        actual_response="",
    )

    assert scores is not None
    assert scores.verdict == "excluded"
    assert scores.primary_failure == "provider_unavailable"
    assert scores.passed is False


def test_detect_provider_unavailable_requires_reasonable_tool_use() -> None:
    trace_entry = {
        "events": [
            {
                "content": {
                    "error_message": "Perplexity rate limit exceeded",
                }
            }
        ]
    }

    assert (
        detect_provider_unavailable(
            expected_tools=["ResearchAgent", "search_web"],
            actual_tool_log=["ask_question"],
            trace_entry=trace_entry,
            actual_response="",
        )
        is None
    )


def test_detect_provider_unavailable_accepts_research_tool_alternative() -> None:
    scores = detect_provider_unavailable(
        expected_tools=["ResearchAgent", "get_company_news_newsapi"],
        actual_tool_log=["ResearchAgent", "search_web"],
        trace_entry={},
        actual_response="NewsAPI rate limit exceeded (100 requests/day on free tier)",
    )

    assert scores is not None
    assert scores.verdict == "excluded"


def test_normalize_verdict_legacy_primary_failure() -> None:
    assert normalize_verdict(passed=False, primary_failure="provider_unavailable") == "excluded"
    assert normalize_verdict(passed=True, primary_failure="provider_unavailable") == "excluded"
    assert normalize_verdict(passed=True, primary_failure="none") == "pass"


def test_normalize_verdict_ignores_default_fail_when_passed() -> None:
    assert normalize_verdict(passed=True, primary_failure="none", verdict="fail") == "pass"


def test_collect_provider_unavailable_messages_deduplicates() -> None:
    messages = collect_provider_unavailable_messages(
        trace_entry={
            "events": [
                {"content": {"error_message": "Perplexity rate limit exceeded"}},
                {"content": {"error_message": "Perplexity rate limit exceeded"}},
            ]
        },
        actual_response="",
    )
    assert len(messages) == 1
