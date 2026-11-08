from __future__ import annotations

from pydantic import BaseModel, ValidationError
import pytest

from app.endpoints.shared import BaseAgentRequest, SystemPromptPreviewRequest

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.mark.parametrize(
    ("request_model", "payload"),
    [
        (BaseAgentRequest, {"message": "hello", "message_id": "message-1"}),
        (SystemPromptPreviewRequest, {}),
    ],
)
def test_request_contract_rejects_invalid_client_timezone(request_model: type[BaseModel], payload: dict[str, str]):
    with pytest.raises(ValidationError, match="valid IANA timezone"):
        request_model.model_validate({**payload, "client_timezone": "Mars/Olympus_Mons"})


def test_request_contract_accepts_valid_or_empty_client_timezone():
    assert (
        BaseAgentRequest.model_validate(
            {"message": "hello", "message_id": "message-1", "client_timezone": "America/New_York"}
        ).client_timezone
        == "America/New_York"
    )
    assert SystemPromptPreviewRequest.model_validate({"client_timezone": ""}).client_timezone == ""
