"""Shared guardrail constants."""

from __future__ import annotations

from config.settings import DEFAULT_GUARDRAIL_LLM_MODEL

PII_GUARDRAIL_ID = "pii_detection"
ADHERENCE_GUARDRAIL_ID = "adherence_detection"
ROOST_OPEN_SAFETY_GUARDRAIL_ID = "roost_open_safety"
MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID = "maximum_response_length"
PROMPT_INJECTION_GUARDRAIL_ID = "prompt_injection_detection"
EMAIL_HTML_COMPATIBILITY_GUARDRAIL_ID = "email_html_compatibility"

GUARDRAIL_POLICY_MAX_LENGTH = 8000
GUARDRAIL_REPLACEMENT_MESSAGE_MAX_LENGTH = 2000

GUARDRAIL_ALLOWED_MODELS: frozenset[str] = frozenset(
    {
        DEFAULT_GUARDRAIL_LLM_MODEL,
        "openrouter/openai/gpt-oss-safeguard-20b",
    }
)
GUARDRAIL_POLICY_NATIVE_MODELS: frozenset[str] = frozenset({"openrouter/openai/gpt-oss-safeguard-20b"})
GUARDRAIL_POLICY_NATIVE_TEMPERATURE = 0.1
GUARDRAIL_POLICY_NATIVE_MAX_TOKENS = 1200

GUARDRAIL_CLEAR_STATE = 0
GUARDRAIL_CAUTION_STATE = -1
GUARDRAIL_BLOCK_STATE = 1
GUARDRAIL_STATES = (GUARDRAIL_CLEAR_STATE, GUARDRAIL_CAUTION_STATE, GUARDRAIL_BLOCK_STATE)
