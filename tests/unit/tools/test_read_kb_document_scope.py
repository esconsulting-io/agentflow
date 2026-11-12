from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.context.tool_context import clear_context, set_knowledge_bases
from framework.exceptions import ToolError
from framework.knowledge import kb_document_reader
from framework.knowledge.kb_source_objects import KBSourceObjectIntegrityError
from framework.plugins.contracts import ScopeRef
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id, set_full_context_fixture

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def reset_tool_context():
    clear_context()
    yield
    clear_context()


@pytest.mark.asyncio
async def test_an_empty_run_scope_disables_kb_documents():
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="contoso",
        user_id=canonical_test_user_id("auth0|reader"),
        agent_id="agent-with-kbs",
    )
    set_knowledge_bases([])

    with pytest.raises(ToolError) as exc_info:
        await kb_document_reader.read_kb_document_page(
            "kb://11111111-1111-4111-8111-111111111111/doc-1", max_lines=0, start_line=1
        )

    assert "KB document not found" in str(exc_info.value)
    assert exc_info.value.error_type == "NOT_FOUND"


@pytest.mark.asyncio
async def test_read_kb_document_denies_empty_signed_projection_before_database_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = canonical_test_user_id("auth0|reader")
    principal = authenticated_principal_fixture(
        user_id=user_id,
        tenant_name="contoso",
        runtime_provider="external",
        runtime_scope_path=({"provider": "external", "scopeType": "account", "scopeId": "account-1"},),
        runtime_context={
            "effectiveConfigDetail": {
                "provider": "external",
                "effectiveResourceBindings": [],
                "governedResourceTypes": ["knowledge_base"],
                "resourceDecisions": [],
            }
        },
    )
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="contoso",
        user_id=user_id,
        agent_id="agent-with-kbs",
        auth_principal=principal,
    )
    database_lookup = AsyncMock(side_effect=AssertionError("must not query outside signed KB scope"))
    monkeypatch.setattr(kb_document_reader, "get_database", database_lookup)

    with pytest.raises(ToolError) as exc_info:
        await kb_document_reader.read_kb_document_page(
            "kb://22222222-2222-4222-8222-222222222222/doc-1", max_lines=0, start_line=1
        )

    assert exc_info.value.error_type == "NOT_FOUND"
    database_lookup.assert_not_awaited()


@pytest.mark.asyncio
async def test_read_kb_document_denies_name_scoped_kb_before_document_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    kb_id = "66666666-6666-4666-8666-666666666666"
    kb_name = "Private operating handbook"
    user_id = canonical_test_user_id("auth0|reader")
    principal = authenticated_principal_fixture(
        user_id=user_id,
        tenant_name="contoso",
        runtime_provider="external",
        runtime_scope_path=({"provider": "external", "scopeType": "account", "scopeId": "account-1"},),
        runtime_context={
            "effectiveConfigDetail": {
                "resourceDecisions": [
                    {
                        "resourceType": "knowledge_base",
                        "resourceId": kb_name,
                        "strategy": "enablement",
                        "registered": True,
                        "version": "v1",
                        "bindingAction": "override",
                        "enabled": False,
                        "scopeType": "account",
                        "scopeId": "account-1",
                    }
                ]
            }
        },
    )
    set_full_context_fixture(
        bearer_token=None, tenant_id="contoso", user_id=user_id, agent_id="agent-with-kbs", auth_principal=principal
    )
    monkeypatch.setattr(
        kb_document_reader,
        "get_database",
        AsyncMock(return_value=SimpleNamespace(get_knowledge_bases=AsyncMock(return_value=[kb_id]))),
    )
    monkeypatch.setattr(
        kb_document_reader,
        "list_knowledge_bases",
        AsyncMock(
            return_value=[
                SimpleNamespace(
                    id=kb_id,
                    name=kb_name,
                    owner_scope=ScopeRef(provider="external", scope_type="account", scope_id="account-1"),
                    source_type="file",
                )
            ]
        ),
    )
    monkeypatch.setattr(kb_document_reader, "can_read_knowledge_base", lambda *_args, **_kwargs: True)
    document_lookup = AsyncMock(side_effect=AssertionError("must not inspect a name-scoped-off KB"))
    monkeypatch.setattr(kb_document_reader, "lookup_kb_document_reference", document_lookup)

    with pytest.raises(ToolError) as exc_info:
        await kb_document_reader.read_kb_document_page(f"kb://{kb_id}/doc-1", max_lines=0, start_line=1)

    assert exc_info.value.error_type == "NOT_FOUND"
    document_lookup.assert_not_awaited()


@pytest.mark.asyncio
async def test_read_kb_document_denies_sibling_owner_even_when_signed_binding_contains_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kb_id = "33333333-3333-4333-8333-333333333333"
    user_id = canonical_test_user_id("auth0|reader")
    principal = authenticated_principal_fixture(
        user_id=user_id,
        tenant_name="contoso",
        runtime_provider="fabrikam",
        runtime_scope_path=({"provider": "fabrikam", "scopeType": "account", "scopeId": "account-1"},),
        runtime_context={
            "effectiveConfigDetail": {
                "provider": "fabrikam",
                "effectiveResourceBindings": [{"resourceType": "knowledge_base", "resourceId": kb_id}],
                "governedResourceTypes": ["knowledge_base"],
                "resourceDecisions": [],
            }
        },
    )
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="contoso",
        user_id=user_id,
        agent_id="agent-with-kbs",
        auth_principal=principal,
    )

    database = SimpleNamespace(get_knowledge_bases=AsyncMock(return_value=[kb_id]))
    monkeypatch.setattr(kb_document_reader, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(kb_document_reader, "runtime_resource_is_enabled", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        kb_document_reader,
        "list_knowledge_bases",
        AsyncMock(
            return_value=[
                SimpleNamespace(
                    id=kb_id,
                    owner_scope=SimpleNamespace(
                        provider="fabrikam",
                        scope_type="account",
                        scope_id="account-2",
                    ),
                )
            ]
        ),
    )
    document_lookup = AsyncMock(side_effect=AssertionError("must not inspect sibling documents"))
    monkeypatch.setattr(kb_document_reader, "lookup_kb_document_reference", document_lookup)

    with pytest.raises(ToolError) as exc_info:
        await kb_document_reader.read_kb_document_page(f"kb://{kb_id}/doc-1", max_lines=0, start_line=1)

    assert exc_info.value.error_type == "NOT_FOUND"
    document_lookup.assert_not_awaited()


@pytest.mark.asyncio
async def test_read_kb_document_denies_scoped_owner_when_runtime_scope_is_omitted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kb_id = "44444444-4444-4444-8444-444444444444"
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="contoso",
        user_id=canonical_test_user_id("auth0|admin"),
        is_tenant_admin=True,
        agent_id="agent-with-kbs",
    )
    database = SimpleNamespace(get_knowledge_bases=AsyncMock(return_value=[kb_id]))
    monkeypatch.setattr(kb_document_reader, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(kb_document_reader, "runtime_resource_is_enabled", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        kb_document_reader,
        "list_knowledge_bases",
        AsyncMock(
            return_value=[
                SimpleNamespace(
                    id=kb_id,
                    owner_scope=SimpleNamespace(
                        provider="fabrikam",
                        scope_type="account",
                        scope_id="downtown",
                    ),
                )
            ]
        ),
    )
    document_lookup = AsyncMock(side_effect=AssertionError("must not inspect a scoped document without scope"))
    monkeypatch.setattr(kb_document_reader, "lookup_kb_document_reference", document_lookup)

    with pytest.raises(ToolError) as exc_info:
        await kb_document_reader.read_kb_document_page(f"kb://{kb_id}/doc-1", max_lines=0, start_line=1)

    assert exc_info.value.error_type == "NOT_FOUND"
    document_lookup.assert_not_awaited()


@pytest.mark.asyncio
async def test_read_kb_document_rejects_workspace_paths_before_lookup():
    with pytest.raises(ToolError, match="kb://<kb_id>/<document_id>"):
        await kb_document_reader.read_kb_document_page("notes.txt", max_lines=0, start_line=1)


@pytest.mark.asyncio
async def test_read_kb_document_surfaces_source_integrity_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    kb_id = "55555555-5555-4555-8555-555555555555"
    document_id = "document-source-object"
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="contoso",
        user_id=canonical_test_user_id("auth0|reader"),
        agent_id="agent-with-kbs",
    )

    class _Database:
        async def get_knowledge_bases(self, _agent_id: str) -> list[str]:
            return [kb_id]

    async def _database() -> _Database:
        return _Database()

    async def _registered_kbs(**_kwargs):
        return [SimpleNamespace(id=kb_id, name="Document KB", owner_scope=None, source_type="file")]

    async def _document_reference(**_kwargs):
        return {"document_id": document_id, "source_file": "report.md", "s3_key": "missing-key"}

    async def _missing_source(**_kwargs):
        raise KBSourceObjectIntegrityError(kb_id=kb_id, document_id=document_id, reason="missing_object")

    monkeypatch.setattr(kb_document_reader, "get_database", _database)
    monkeypatch.setattr(kb_document_reader, "list_knowledge_bases", _registered_kbs)
    monkeypatch.setattr(kb_document_reader, "can_read_knowledge_base", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(kb_document_reader, "lookup_kb_document_reference", _document_reference)
    monkeypatch.setattr(kb_document_reader, "read_kb_source_object", _missing_source)

    with pytest.raises(ToolError, match="Refresh or re-ingest"):
        await kb_document_reader.read_kb_document_page(f"kb://{kb_id}/{document_id}", max_lines=0, start_line=1)


@pytest.mark.asyncio
async def test_read_kb_document_denies_managed_file_before_storage_read(monkeypatch: pytest.MonkeyPatch) -> None:
    kb_id = "44444444-4444-4444-8444-444444444444"
    document_id = "doc-blocked"
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="contoso",
        user_id=canonical_test_user_id("auth0|reader"),
        agent_id="agent-with-kbs",
    )

    class _Database:
        async def get_knowledge_bases(self, _agent_id: str) -> list[str]:
            return [kb_id]

    monkeypatch.setattr(kb_document_reader, "get_database", AsyncMock(return_value=_Database()))
    monkeypatch.setattr(
        kb_document_reader,
        "list_knowledge_bases",
        AsyncMock(return_value=[SimpleNamespace(id=kb_id, name="Document KB", owner_scope=None, source_type="file")]),
    )
    monkeypatch.setattr(kb_document_reader, "can_read_knowledge_base", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        kb_document_reader,
        "lookup_kb_document_reference",
        AsyncMock(
            return_value={
                "document_id": document_id,
                "source_file": "blocked.md",
                "s3_key": "kb/blocked.md",
            }
        ),
    )
    monkeypatch.setattr(kb_document_reader, "runtime_managed_file_is_enabled", lambda *_args, **_kwargs: False)
    storage_read = AsyncMock(side_effect=AssertionError("must not read scoped-off file"))
    monkeypatch.setattr(kb_document_reader, "read_kb_source_object", storage_read)

    with pytest.raises(ToolError) as exc_info:
        await kb_document_reader.read_kb_document_page(f"kb://{kb_id}/{document_id}", max_lines=0, start_line=1)

    assert exc_info.value.error_type == "NOT_FOUND"
    storage_read.assert_not_awaited()
