from datetime import datetime, timezone

import pytest

from app.endpoints.knowledge_bases.list_get import _serialize_catalog_row

pytestmark = pytest.mark.unit


def test_catalog_row_exposes_tenant_wide_availability():
    now = datetime(2026, 7, 18, tzinfo=timezone.utc)
    row = {
        "id": "kb-1",
        "name": "Support",
        "description": "Support handbook",
        "config": {"embedding_model": "openai/text-embedding-3-large"},
        "is_public": True,
        "created_by_user_id": None,
        "created_at": now,
        "updated_at": now,
        "enrichment_completed_at": None,
        "chunk_count": 2,
        "document_count": 1,
        "available": False,
    }

    serialized = _serialize_catalog_row(row)
    assert serialized["available"] is False
    assert serialized["embedding_model"] == "openai/text-embedding-3-large"

    legacy_serialized = _serialize_catalog_row({**row, "config": {}})
    assert legacy_serialized["embedding_model"] is None
