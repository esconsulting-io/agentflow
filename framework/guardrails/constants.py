"""Shared guardrail constants."""

from __future__ import annotations

from enum import StrEnum

PII_GUARDRAIL_ID = "pii_detection"
ADHERENCE_GUARDRAIL_ID = "adherence_detection"
ROOST_OPEN_SAFETY_GUARDRAIL_ID = "roost_open_safety"
MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID = "maximum_response_length"
PROMPT_INJECTION_GUARDRAIL_ID = "prompt_injection_detection"
EMAIL_HTML_COMPATIBILITY_GUARDRAIL_ID = "email_html_compatibility"
CITATION_MARKUP_GUARDRAIL_ID = "citation_markup"

GPT_OSS_SAFEGUARD_MODEL = "openrouter/openai/gpt-oss-safeguard-20b"
GUARDRAIL_POLICY_NATIVE_MODELS: frozenset[str] = frozenset({GPT_OSS_SAFEGUARD_MODEL})
GUARDRAIL_POLICY_NATIVE_TEMPERATURE = 0.1
GUARDRAIL_POLICY_NATIVE_MAX_TOKENS = 1200

GUARDRAIL_CLEAR_STATE = 0
GUARDRAIL_CAUTION_STATE = -1
GUARDRAIL_BLOCK_STATE = 1
GUARDRAIL_STATES = (GUARDRAIL_CLEAR_STATE, GUARDRAIL_CAUTION_STATE, GUARDRAIL_BLOCK_STATE)


class GuardrailEvaluationStatus(StrEnum):
    """``status`` of a guardrail evaluation record, persisted in ``conversation_runs.metadata.guardrails``.

    ``allowed`` / ``caution`` / ``flagged`` / ``blocked`` are verdict outcomes; ``failed_open`` and ``failed_closed``
    mean the evaluation could not complete (background runs continue, blocking runs refuse). A positive background
    prompt verdict moves through ``block_pending`` → ``block_applying`` and ends ``blocked``, ``superseded`` (a newer
    turn made it moot) or ``blocked_not_applied`` (the replacement could not be applied). A background response
    verdict is ``flagged``, then ``remediated`` (a corrected answer replaced the published one) or ``replaced`` (the
    configured message replaced it); a flagged response that was left as published carries a
    ``remediation_skip_reason``.
    """

    ALLOWED = "allowed"
    CAUTION = "caution"
    FLAGGED = "flagged"
    BLOCKED = "blocked"
    FAILED_OPEN = "failed_open"
    FAILED_CLOSED = "failed_closed"
    BLOCK_PENDING = "block_pending"
    BLOCK_APPLYING = "block_applying"
    SUPERSEDED = "superseded"
    BLOCKED_NOT_APPLIED = "blocked_not_applied"
    REMEDIATED = "remediated"
    REPLACED = "replaced"
