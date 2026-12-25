"""Guardrail setting validators keep submitted text exactly and never repair it."""

from __future__ import annotations

import pytest

from agentflow_core.guardrails.validation import (
    validate_guardrail_model_id,
    validate_guardrail_policy,
    validate_guardrail_replacement_message,
)


def test_guardrail_text_validation_preserves_exact_text() -> None:
    assert validate_guardrail_policy("  Keep this spacing.  ") == "  Keep this spacing.  "
    assert validate_guardrail_replacement_message("  Blocked with spacing.  ") == "  Blocked with spacing.  "


def test_guardrail_model_validation_rejects_whitespace_repair() -> None:
    with pytest.raises(ValueError, match="model cannot include leading or trailing whitespace"):
        validate_guardrail_model_id(" openai/gpt-5.4-mini ")
