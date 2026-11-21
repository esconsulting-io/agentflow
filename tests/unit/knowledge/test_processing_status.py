from datetime import datetime, timezone
from uuid import uuid4

import pytest

from app.endpoints.knowledge_bases.list_get import _catalog_fields
from framework.knowledge.kb_persistence import build_kb_cache_fingerprint
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.knowledge.processing_status import get_processing_status
from framework.knowledge.scope_policy import KnowledgeBaseScopeAuthority

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.mark.parametrize("source_type", ["file", "website"])
@pytest.mark.parametrize("status", [None, "ready", "processing", "failed"])
def test_catalog_and_runtime_report_only_recorded_status(source_type, status):
    source_config = {"processing_status": status}
    kb = KnowledgeBase(
        name="Recorded status",
        description="",
        tenant="status-test",
        source_type=source_type,
        source_config=source_config,
    )
    now = datetime.now(timezone.utc)
    row = {
        "id": str(uuid4()),
        "name": kb.name,
        "description": "",
        "config": {"source_type": source_type, "source_config": source_config},
        "is_public": True,
        "created_by_user_id": None,
        "created_at": now,
        "updated_at": now,
        "enrichment_completed_at": None,
        "chunk_count": 10,
        "document_count": 2,
        "file_count": 2,
        "source_index_empty": False,
        "available": True,
        "owner_provider": None,
        "owner_scope_type": None,
        "owner_scope_id": None,
        "managed_by": None,
        "has_source_inventory": False,
        "visible_processing_status": None,
    }
    fields = _catalog_fields(row, scope_authority=KnowledgeBaseScopeAuthority(), can_write=False, agents=[])
    assert fields["processing_status"] == status
    assert kb.to_dict()["processing_status"] == status


def test_processing_transitions_do_not_invalidate_the_index():
    kb = KnowledgeBase(name="Status fingerprint", description="", tenant="status-test", source_config={})
    fingerprint = build_kb_cache_fingerprint(kb)
    for status in (None, "queued", "processing", "ready", "failed"):
        kb.source_config["processing_status"] = status
        assert build_kb_cache_fingerprint(kb) == fingerprint


@pytest.mark.parametrize(
    "config",
    [
        {"processing_status": "completed"},
        {"processing_status": 100},
        {"processing_status": "ready", "website": {"processing_status": "ready"}},
    ],
)
def test_runtime_rejects_legacy_or_duplicate_stored_status(config):
    with pytest.raises(ValueError, match="processing status"):
        get_processing_status(config)
