from datetime import datetime, timezone

import pytest

from app.endpoints.knowledge_bases.list_get import _catalog_fields
from app.endpoints.knowledge_bases.response_models import KnowledgeBaseSummary
from framework.knowledge.kb_persistence import build_kb_config_dict
from framework.knowledge.scope_policy import KnowledgeBaseScopeAuthority
from framework.plugins.contracts import ScopeRef
from framework.services.catalog_agent_associations import AgentRef
from tests.fixtures.knowledge_bases import make_knowledge_base

pytestmark = pytest.mark.unit

NOW = datetime(2026, 7, 18, tzinfo=timezone.utc)


def _row(**overrides: object) -> dict[str, object]:
    return {
        "id": "kb-1",
        "name": "Policy",
        "description": None,
        "config": build_kb_config_dict(make_knowledge_base()),
        "is_public": True,
        "created_by_user_id": None,
        "created_at": NOW,
        "updated_at": NOW,
        "enrichment_completed_at": None,
        "chunk_count": 0,
        "document_count": 0,
        "file_count": 0,
        "source_index_empty": False,
        "available": True,
        "owner_provider": None,
        "owner_scope_type": None,
        "owner_scope_id": None,
        "managed_by": None,
        "has_source_inventory": False,
        "visible_processing_status": None,
        **overrides,
    }


def _summary(row: dict[str, object], **kwargs: object) -> KnowledgeBaseSummary:
    fields = {"scope_authority": KnowledgeBaseScopeAuthority(), "can_write": False, "agents": [], **kwargs}
    return KnowledgeBaseSummary.model_validate(_catalog_fields(row, **fields))  # type: ignore[arg-type]


def test_catalog_row_exposes_tenant_wide_availability_and_standard_fields():
    summary = _summary(
        _row(
            description="Support handbook",
            config={"embedding_model": "openai/text-embedding-3-large"},
            chunk_count=2,
            document_count=1,
            file_count=1,
            available=False,
            owner_provider="fabrikam",
            owner_scope_type="hq",
            owner_scope_id="hq-1",
        ),
        agents=[AgentRef(id="agent-1", name="Support Agent")],
    )

    assert summary.available is False
    assert summary.embedding_model == "openai/text-embedding-3-large"
    assert summary.owner_scope == ScopeRef(provider="fabrikam", scope_type="hq", scope_id="hq-1")
    assert summary.scope_relation == "out_of_scope"
    assert summary.editable is False
    assert summary.source == "custom"
    assert summary.default_for_new_agent is False
    assert [agent.model_dump() for agent in summary.agents] == [{"id": "agent-1", "name": "Support Agent"}]
    assert _summary(_row()).embedding_model == "openai/text-embedding-3-small"


def test_only_system_kb_rows_are_system_sourced():
    assert _summary(_row(managed_by="system_kb")).source == "system"
    assert _summary(_row(managed_by="something_else")).source == "custom"


def test_tenant_wide_catalog_row_is_editable_when_caller_can_write():
    summary = _summary(_row(), can_write=True)

    assert summary.owner_scope is None
    assert summary.scope_relation == "tenant"
    assert summary.editable is True


def test_catalog_row_exposes_local_and_inherited_management_relations():
    product = ScopeRef(provider="fabrikam", scope_type="product", scope_id="product-1")
    account = ScopeRef(provider="fabrikam", scope_type="account", scope_id="account-1")
    authority = KnowledgeBaseScopeAuthority(selected_path=(product, account))
    base_row = _row(owner_provider="fabrikam", owner_scope_type="product", owner_scope_id="product-1")

    inherited = _summary(base_row, scope_authority=authority)
    local = _summary(
        {**base_row, "owner_scope_type": "account", "owner_scope_id": "account-1"},
        scope_authority=authority,
        can_write=True,
    )

    assert (inherited.scope_relation, inherited.editable) == ("inherited", False)
    assert (local.scope_relation, local.editable) == ("local", True)


def test_catalog_row_is_not_editable_without_write_authority():
    account = ScopeRef(provider="fabrikam", scope_type="account", scope_id="account-1")
    authority = KnowledgeBaseScopeAuthority(selected_path=(account,))
    row = _row(
        created_by_user_id="another-user",
        owner_provider="fabrikam",
        owner_scope_type="account",
        owner_scope_id="account-1",
    )

    summary = _summary(row, scope_authority=authority, can_write=False)

    assert summary.scope_relation == "local"
    assert summary.editable is False
