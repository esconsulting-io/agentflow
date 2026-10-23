from datetime import datetime, timezone

import pytest

from app.endpoints.knowledge_bases.list_get import _serialize_catalog_row
from framework.knowledge.scope_policy import KnowledgeBaseScopeAuthority
from framework.plugins.contracts import ScopeRef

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
        "file_count": 1,
        "source_processing_status": "completed",
        "source_index_empty": False,
        "available": False,
        "owner_provider": "xplor",
        "owner_scope_type": "hq",
        "owner_scope_id": "hq-1",
    }

    serialized = _serialize_catalog_row(row)
    assert serialized["available"] is False
    assert serialized["embedding_model"] == "openai/text-embedding-3-large"
    assert serialized["owner_scope"] == {
        "provider": "xplor",
        "scope_type": "hq",
        "scope_id": "hq-1",
    }
    assert serialized["scope_relation"] == "unknown"
    assert serialized["can_manage"] is False

    legacy_serialized = _serialize_catalog_row({**row, "config": {}})
    assert legacy_serialized["embedding_model"] is None


def test_ownerless_legacy_catalog_row_is_manageable_when_caller_can_write():
    now = datetime(2026, 7, 18, tzinfo=timezone.utc)
    row = {
        "id": "legacy-kb",
        "name": "Legacy",
        "description": None,
        "config": {},
        "is_public": True,
        "created_by_user_id": None,
        "created_at": now,
        "updated_at": now,
        "enrichment_completed_at": None,
        "chunk_count": 0,
        "document_count": 0,
        "file_count": 0,
        "source_processing_status": "completed",
        "source_index_empty": False,
        "available": True,
        "owner_provider": None,
        "owner_scope_type": None,
        "owner_scope_id": None,
    }

    serialized = _serialize_catalog_row(row, can_write=True)

    assert serialized["owner_scope"] is None
    assert serialized["scope_relation"] == "unknown"
    assert serialized["can_manage"] is True


def test_catalog_row_exposes_local_and_inherited_management_relations():
    product = ScopeRef(provider="xplor", scope_type="product", scope_id="product-1")
    account = ScopeRef(provider="xplor", scope_type="account", scope_id="account-1")
    authority = KnowledgeBaseScopeAuthority(selected_path=(product, account))
    base_row = {
        "id": "kb-1",
        "name": "Policy",
        "description": None,
        "config": {},
        "is_public": True,
        "created_by_user_id": None,
        "created_at": None,
        "updated_at": None,
        "enrichment_completed_at": None,
        "chunk_count": 0,
        "document_count": 0,
        "file_count": 0,
        "source_processing_status": "completed",
        "source_index_empty": False,
        "available": True,
        "owner_provider": "xplor",
        "owner_scope_type": "product",
        "owner_scope_id": "product-1",
    }

    inherited = _serialize_catalog_row(base_row, scope_authority=authority)
    local = _serialize_catalog_row(
        {
            **base_row,
            "owner_scope_type": "account",
            "owner_scope_id": "account-1",
        },
        scope_authority=authority,
        can_write=True,
    )

    assert (inherited["scope_relation"], inherited["can_manage"]) == ("inherited", False)
    assert (local["scope_relation"], local["can_manage"]) == ("local", True)


def test_catalog_row_does_not_offer_management_without_write_authority():
    account = ScopeRef(provider="xplor", scope_type="account", scope_id="account-1")
    authority = KnowledgeBaseScopeAuthority(selected_path=(account,))
    row = {
        "id": "kb-1",
        "name": "Policy",
        "description": None,
        "config": {},
        "is_public": True,
        "created_by_user_id": "another-user",
        "created_at": None,
        "updated_at": None,
        "enrichment_completed_at": None,
        "chunk_count": 0,
        "document_count": 0,
        "file_count": 0,
        "source_processing_status": "completed",
        "source_index_empty": False,
        "available": True,
        "owner_provider": "xplor",
        "owner_scope_type": "account",
        "owner_scope_id": "account-1",
    }

    serialized = _serialize_catalog_row(row, scope_authority=authority, can_write=False)

    assert serialized["scope_relation"] == "local"
    assert serialized["can_manage"] is False
