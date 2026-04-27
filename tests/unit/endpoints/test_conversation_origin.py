from __future__ import annotations

from app.endpoints.execution import _conversation_creation_payload_from_request
from app.endpoints.shared import BaseAgentRequest


def test_creation_payload_uses_explicit_origin_columns_and_legacy_metadata() -> None:
    request = BaseAgentRequest(
        message="hello",
        conversation_id="conv_1",
        message_id="msg_1",
        source="sidebar",
        source_id="006_opportunity",
        source_metadata={
            "record_type": "opportunity",
            "record_id": "006_opportunity",
            "record_name": "Big Renewal",
        },
    )

    metadata, source, source_id, source_metadata = _conversation_creation_payload_from_request(
        request,
        default_source="playground",
    )

    assert source == "sidebar"
    assert source_id == "006_opportunity"
    assert source_metadata == {
        "record_type": "opportunity",
        "record_id": "006_opportunity",
        "record_name": "Big Renewal",
    }
    assert metadata["source"] == "sidebar"
    assert metadata["source_id"] == "006_opportunity"
    assert metadata["record_type"] == "opportunity"
    assert metadata["record_id"] == "006_opportunity"


def test_creation_payload_derives_account_origin_from_session_context() -> None:
    request = BaseAgentRequest(
        message="summarize this account",
        conversation_id="conv_1",
        message_id="msg_1",
        session_context={
            "source": "sidebar",
            "page": {
                "page_id": "account-detail",
                "page_label": "Account Detail",
                "route": {
                    "path": "/accounts/001_account",
                    "params": {"uuid": "001_account"},
                },
            },
        },
    )

    metadata, source, source_id, source_metadata = _conversation_creation_payload_from_request(
        request,
        default_source="playground",
    )

    assert source == "sidebar"
    assert source_id == "001_account"
    assert source_metadata is not None
    assert source_metadata["page_id"] == "account-detail"
    assert source_metadata["record_type"] == "account"
    assert source_metadata["record_id"] == "001_account"
    assert metadata["record_type"] == "account"
    assert metadata["record_id"] == "001_account"
