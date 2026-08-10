"""Direct coverage for LiteLLMService._is_missing_previous_response_error.

Regression guard: production OpenAI/litellm errors surface as
``Previous response with id 'resp_...' not found`` — the detector used to only
match the legacy ``Response with id=...`` form, so
``InvalidPreviousResponseIdError`` never fired and
``ResponseChainManager.handle_stale_id_error`` recovery was silently skipped.
"""

from __future__ import annotations

import pytest

from framework.llm.litellm_service import LiteLLMService

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "message",
    [
        "Response with id=resp_abc123 not found",
        "response with id=resp_abc123 not found",
        "Previous response with id 'resp_abc123' not found.",
        "previous response with id 'resp_abc123' not found",
    ],
)
def test_detects_both_provider_error_formats_for_matching_id(message: str) -> None:
    assert LiteLLMService._is_missing_previous_response_error(
        RuntimeError(message),
        "resp_abc123",
    )


@pytest.mark.parametrize(
    "message",
    [
        "Response with id=resp_other not found",
        "Previous response with id 'resp_other' not found",
        "Response with id=resp_abc1234 not found",
        "Response with id=RESP_ABC123 not found",
    ],
)
def test_rejects_stale_pointer_when_provider_id_differs_from_client_id(message: str) -> None:
    assert not LiteLLMService._is_missing_previous_response_error(
        RuntimeError(message),
        "resp_abc123",
    )


@pytest.mark.parametrize(
    "message",
    [
        "rate limit exceeded",
        "Response with id=resp_abc123 was rejected",
        "Previous response with id 'resp_abc123' is expired",
        "unrelated bad request",
    ],
)
def test_rejects_errors_missing_not_found_marker(message: str) -> None:
    assert not LiteLLMService._is_missing_previous_response_error(
        RuntimeError(message),
        "resp_abc123",
    )


def test_rejects_not_found_message_without_response_id_format() -> None:
    assert not LiteLLMService._is_missing_previous_response_error(
        RuntimeError("model not found"),
        "resp_abc123",
    )


@pytest.mark.parametrize("previous_response_id", [None, "", "   "])
def test_rejects_when_previous_response_id_is_missing_or_blank(previous_response_id) -> None:
    assert not LiteLLMService._is_missing_previous_response_error(
        RuntimeError("Previous response with id 'resp_abc123' not found"),
        previous_response_id,
    )


def test_rejects_when_previous_response_id_is_not_a_string() -> None:
    assert not LiteLLMService._is_missing_previous_response_error(
        RuntimeError("Previous response with id 'resp_abc123' not found"),
        12345,  # type: ignore[arg-type]
    )
