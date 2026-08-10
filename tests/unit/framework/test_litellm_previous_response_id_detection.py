"""Direct coverage for LiteLLMService._is_missing_previous_response_error.

Regression guard: production OpenAI/litellm errors surface as
``Previous response with id 'resp_...' not found`` — the detector used to only
match the legacy ``Response with id=...`` form, so
``InvalidPreviousResponseIdError`` never fired and
``ResponseChainManager.handle_stale_id_error`` recovery was silently skipped.
"""

from __future__ import annotations

from litellm.exceptions import BadRequestError
import pytest

from framework.llm.litellm_service import LiteLLMService

pytestmark = pytest.mark.unit


def _bad_request(message: str, *, body: dict | None = None) -> BadRequestError:
    return BadRequestError(
        message=message,
        model="gpt-5.4",
        llm_provider="openai",
        body=body,
    )


def test_detects_structured_previous_response_not_found_error() -> None:
    assert LiteLLMService._is_missing_previous_response_error(
        _bad_request(
            "request rejected",
            body={
                "code": "previous_response_not_found",
                "message": "request rejected",
                "param": "previous_response_id",
                "type": "invalid_request_error",
            },
        ),
        "resp_abc123",
    )


@pytest.mark.parametrize(
    ("code", "param"),
    [
        ("response_not_found", "previous_response_id"),
        ("previous_response_not_found", "response_id"),
        (None, "previous_response_id"),
    ],
)
def test_rejects_other_structured_bad_requests(code: str | None, param: str) -> None:
    assert not LiteLLMService._is_missing_previous_response_error(
        _bad_request(
            "request rejected",
            body={
                "code": code,
                "message": "request rejected",
                "param": param,
                "type": "invalid_request_error",
            },
        ),
        "resp_abc123",
    )


@pytest.mark.parametrize(
    "message",
    [
        "Response with id=resp_abc123 not found",
        "Previous response with id 'resp_abc123' not found.",
    ],
)
def test_detects_observed_litellm_message_formats(message: str) -> None:
    assert LiteLLMService._is_missing_previous_response_error(
        _bad_request(message),
        "resp_abc123",
    )


@pytest.mark.parametrize(
    "message",
    [
        "Response with id=resp_other not found",
        "Previous response with id 'resp_other' not found",
        "Response with id=resp_abc1234 not found",
        "Response with id=RESP_ABC123 not found",
        "response with id=resp_abc123 not found",
        "previous response with id 'resp_abc123' not found",
        "Previous response with id 'resp_abc123' is expired",
        "model not found",
    ],
)
def test_rejects_unrecognized_litellm_messages(message: str) -> None:
    assert not LiteLLMService._is_missing_previous_response_error(
        _bad_request(message),
        "resp_abc123",
    )


def test_rejects_non_litellm_exception_even_when_message_matches() -> None:
    assert not LiteLLMService._is_missing_previous_response_error(
        RuntimeError("Previous response with id 'resp_abc123' not found"),
        "resp_abc123",
    )


@pytest.mark.parametrize("previous_response_id", [None, "", "   "])
def test_rejects_when_previous_response_id_is_missing_or_blank(previous_response_id) -> None:
    assert not LiteLLMService._is_missing_previous_response_error(
        _bad_request("Previous response with id 'resp_abc123' not found"),
        previous_response_id,
    )


def test_rejects_when_previous_response_id_is_not_a_string() -> None:
    assert not LiteLLMService._is_missing_previous_response_error(
        _bad_request("Previous response with id 'resp_abc123' not found"),
        12345,  # type: ignore[arg-type]
    )
