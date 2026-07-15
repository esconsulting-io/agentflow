from __future__ import annotations

from datetime import UTC, datetime
import json

from fastapi import HTTPException
import pytest

from app.asgi import app
from app.endpoints.knowledge_bases.create_from_files import _accepted_creation_operation_response
from app.endpoints.knowledge_bases.idempotency import require_idempotency_key

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_operation_api_and_capability_contract_are_in_openapi() -> None:
    schema = app.openapi()
    paths = schema["paths"]

    assert "/api/v1/knowledge-bases/capabilities" in paths
    assert "/api/v1/knowledge-base-operations" in paths
    assert "/api/v1/knowledge-base-operations/{operation_id}" in paths
    assert "/api/v1/knowledge-base-operations/{operation_id}/cancel" in paths
    assert "/api/v1/knowledge-base-operations/{operation_id}/retry" in paths
    assert "/api/v1/knowledge-base-operations/{operation_id}/dismiss" in paths
    retry_headers = paths["/api/v1/knowledge-base-operations/{operation_id}/retry"]["post"]["parameters"]
    assert any(parameter["name"] == "Idempotency-Key" and parameter["in"] == "header" for parameter in retry_headers)


def test_all_runtime_kb_loaders_require_active_rows() -> None:
    from framework.knowledge import kb_lookup, knowledge_base as knowledge_base_module
    from framework.knowledge_bases import registry

    sources = [
        kb_lookup.__file__,
        knowledge_base_module.__file__,
        registry.__file__,
    ]
    for source in sources:
        with open(source, encoding="utf-8") as source_file:  # noqa: PTH123
            content = source_file.read()
        assert "is_active" in content


@pytest.mark.parametrize("value", [None, "", " ", " key", "key ", "x" * 256])
def test_creation_idempotency_key_rejects_noncanonical_headers(value: str | None) -> None:
    with pytest.raises(HTTPException) as exc_info:
        require_idempotency_key(value)

    assert exc_info.value.status_code == 400


def test_creation_idempotency_key_accepts_canonical_header() -> None:
    assert require_idempotency_key("kb-create-123") == "kb-create-123"


def test_file_creation_operation_uses_the_202_runtime_contract() -> None:
    now = datetime.now(UTC)
    response = _accepted_creation_operation_response(
        {
            "id": "operation-123",
            "name": "Enterprise handbook",
            "source_type": "files",
            "status": "processing",
            "attempt": {"id": "attempt-123", "number": 1, "stage": "index", "progress_percent": 50},
            "allowed_actions": ["cancel"],
            "version": 1,
            "created_at": now,
            "updated_at": now,
        }
    )

    assert response.status_code == 202
    assert response.headers["location"] == "/api/v1/knowledge-base-operations/operation-123"
    assert json.loads(response.body)["status"] == "processing"
