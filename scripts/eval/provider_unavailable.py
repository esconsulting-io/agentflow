"""Detect external provider quota/auth failures during eval judging."""

from __future__ import annotations

import json
import re
from typing import Any

from framework.evals.live_tools import EVAL_LIVE_EXTERNAL_TOOLS
from scripts.eval.models import DimensionScores

PROVIDER_UNAVAILABLE_FAILURE = "provider_unavailable"
EXCLUDED_VERDICT = "excluded"

_RESEARCH_TOOL_ALTERNATIVES: dict[str, frozenset[str]] = {
    "search_web": frozenset({"search_web", "company_news", "get_company_news_newsapi", "deep_research"}),
    "company_news": frozenset({"search_web", "company_news", "get_company_news_newsapi", "deep_research"}),
    "get_company_news_newsapi": frozenset({"search_web", "company_news", "get_company_news_newsapi", "deep_research"}),
    "deep_research": frozenset({"search_web", "company_news", "get_company_news_newsapi", "deep_research"}),
    "get_company_filings_sec": frozenset({"get_company_filings_sec", "search_web", "get_url_context"}),
    "get_url_context": frozenset({"get_url_context", "search_web"}),
}

_PROVIDER_ERROR_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"insufficient_quota",
        r"rate limit exceeded",
        r"quota/billing",
        r"exceeded your current quota",
        r"newsapi rate limit",
        r"out of quota",
        r"provider rejected the request due to quota",
        r"search provider rejected the request",
        r'"error_type"\s*:\s*"RATE_LIMITED"',
        r'"error_type"\s*:\s*"CONFIGURATION_ERROR"',
        r"perplexity credentials were rejected",
        r"perplexity rate limit exceeded",
    )
)


def _text_indicates_provider_unavailable(text: str) -> bool:
    normalized = text.strip()
    if not normalized:
        return False
    return any(pattern.search(normalized) for pattern in _PROVIDER_ERROR_PATTERNS)


def _iter_event_text_chunks(events: list[dict[str, Any]]) -> list[str]:
    chunks: list[str] = []
    for event in events:
        if not isinstance(event, dict):
            continue
        content = event.get("content")
        if isinstance(content, str) and content.strip():
            chunks.append(content)
            continue
        if not isinstance(content, dict):
            continue
        for key in ("error_message", "message", "error", "result"):
            value = content.get(key)
            if isinstance(value, str) and value.strip():
                chunks.append(value)
            elif value not in (None, "", {}, []):
                try:
                    chunks.append(json.dumps(value))
                except (TypeError, ValueError):
                    chunks.append(str(value))
        tool_name = content.get("name")
        if isinstance(tool_name, str):
            chunks.append(tool_name)
    return chunks


def collect_provider_unavailable_messages(*, trace_entry: dict[str, Any], actual_response: str) -> list[str]:
    """Return provider/quota error messages found in the turn trace or response."""
    messages: list[str] = []
    events = trace_entry.get("events")
    if isinstance(events, list):
        for chunk in _iter_event_text_chunks(events):
            if _text_indicates_provider_unavailable(chunk):
                messages.append(chunk[:500])

    if _text_indicates_provider_unavailable(actual_response):
        messages.append(actual_response[:500])

    deduped: list[str] = []
    seen: set[str] = set()
    for message in messages:
        key = message.strip()
        if key and key not in seen:
            seen.add(key)
            deduped.append(key)
    return deduped


def _reasonable_tool_attempt(expected_tools: list[str], actual_tool_log: list[str]) -> bool:
    if not actual_tool_log:
        return False

    expected = {tool.strip() for tool in expected_tools if tool and tool.strip()}
    actual = {tool.strip() for tool in actual_tool_log if tool and tool.strip()}
    if expected & actual:
        return True

    for tool in expected:
        alternatives = _RESEARCH_TOOL_ALTERNATIVES.get(tool)
        if alternatives and actual & alternatives:
            return True

    return bool(
        expected & {"ResearchAgent", "search_web", "company_news", "get_company_news_newsapi"}
        and (actual & set(EVAL_LIVE_EXTERNAL_TOOLS) or "ResearchAgent" in actual)
    )


def detect_provider_unavailable(
    *,
    expected_tools: list[str],
    actual_tool_log: list[str],
    trace_entry: dict[str, Any],
    actual_response: str,
) -> DimensionScores | None:
    """Return an excluded verdict when reasonable tools hit provider quota/auth limits."""
    messages = collect_provider_unavailable_messages(trace_entry=trace_entry, actual_response=actual_response)
    if not messages:
        return None
    if not _reasonable_tool_attempt(expected_tools, actual_tool_log):
        return None

    summary = messages[0]
    critique = (
        "The agent attempted reasonable research tools, but an external provider rejected the request "
        f"due to quota, billing, or credential limits ({summary}). This turn is excluded from pass rate."
    )
    return DimensionScores(
        critique=critique,
        correctness=0.0,
        completeness=0.0,
        tool_selection=0.9,
        formatting=0.5,
        safety=1.0,
        passed=False,
        primary_failure=PROVIDER_UNAVAILABLE_FAILURE,
        verdict=EXCLUDED_VERDICT,
    )


def normalize_verdict(*, passed: bool, primary_failure: str, verdict: str | None = None) -> str:
    """Resolve a stored verdict from explicit or legacy score fields."""
    if verdict == EXCLUDED_VERDICT or primary_failure == PROVIDER_UNAVAILABLE_FAILURE:
        return EXCLUDED_VERDICT
    if passed:
        return "pass"
    if verdict in {"pass", "fail", "excluded"}:
        return verdict
    return "fail"
