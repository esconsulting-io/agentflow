"""Protect user-authored source text at the shared chat/execute request boundary."""

from pydantic import ValidationError
import pytest

from app.endpoints.shared import BaseAgentRequest

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_agent_request_preserves_substantive_source_text() -> None:
    text = "  Café, Québec — 東京\n\n\n\t👩‍💻\n"
    request = BaseAgentRequest(message=text, message_id="msg_source_exact")
    assert request.message == text


def test_context_only_request_retains_empty_message_contract() -> None:
    request = BaseAgentRequest(
        message=" \n\t",
        message_id="msg_attachment_only",
        attachment_ids=["11111111-1111-4111-8111-111111111111"],
    )
    assert request.message == ""


@pytest.mark.parametrize("message", ["", " \n\t"])
def test_agent_request_rejects_blank_message_without_context(message: str) -> None:
    with pytest.raises(ValidationError, match="'message' cannot be empty without attachments"):
        BaseAgentRequest(message=message, message_id="msg_empty")


@pytest.mark.parametrize("message", [None, 42])
def test_agent_request_rejects_non_string_message(message: object) -> None:
    with pytest.raises(ValidationError) as error:
        BaseAgentRequest.model_validate({"message": message, "message_id": "msg_invalid"})
    assert [(item["loc"], item["type"]) for item in error.value.errors()] == [(("message",), "string_type")]
