"""Reject malformed viewer context before chat or prompt preview preparation."""

from uuid import uuid4

from pydantic import ValidationError
import pytest

from agentflow_core.app.endpoints.shared import BaseAgentRequest, SystemPromptPreviewRequest


@pytest.mark.parametrize("request_model", [BaseAgentRequest, SystemPromptPreviewRequest])
@pytest.mark.parametrize("viewer_id", ["not-a-uuid", "AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA", None])
def test_invalid_viewer_id_is_a_request_validation_error(request_model, viewer_id):
    required = {"message": "Inspect this", "message_id": "msg_viewer"} if request_model is BaseAgentRequest else {}
    with pytest.raises(ValidationError) as error:
        request_model(**required, session_context={"artifact_viewer_id": viewer_id})
    assert error.value.errors()[0]["loc"] == ("session_context",)


@pytest.mark.parametrize("request_model", [BaseAgentRequest, SystemPromptPreviewRequest])
def test_exact_viewer_id_and_other_context_namespaces_are_preserved(request_model):
    required = {"message": "Inspect this", "message_id": "msg_viewer"} if request_model is BaseAgentRequest else {}
    context = {"artifact_viewer_id": str(uuid4()), "page": {"path": "/demo"}}
    assert request_model(**required, session_context=context).session_context == context
