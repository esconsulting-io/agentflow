from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.context.tool_context import clear_context, set_knowledge_bases
from framework.exceptions import ToolError
from framework.knowledge.kb_source_objects import KBSourceObjectIntegrityError
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id, set_full_context_fixture
from tools.basic import file_operations

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def reset_tool_context():
    clear_context()
    yield
    clear_context()


@pytest.mark.asyncio
async def test_read_file_empty_run_scope_disables_kb_documents():
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="syncly",
        user_id=canonical_test_user_id("auth0|reader"),
        agent_id="agent-with-kbs",
    )
    set_knowledge_bases([])

    with pytest.raises(ToolError) as exc_info:
        await file_operations._read_kb_document("kb-1", "doc-1")

    assert "KB document not found" in str(exc_info.value)
    assert exc_info.value.error_type == "NOT_FOUND"


@pytest.mark.asyncio
async def test_read_kb_document_denies_empty_signed_projection_before_database_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = canonical_test_user_id("auth0|reader")
    principal = authenticated_principal_fixture(
        user_id=user_id,
        tenant_name="syncly",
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
        tenant_id="syncly",
        user_id=user_id,
        agent_id="agent-with-kbs",
        auth_principal=principal,
    )
    database_lookup = AsyncMock(side_effect=AssertionError("must not query outside signed KB scope"))
    monkeypatch.setattr(file_operations, "get_database", database_lookup)

    with pytest.raises(ToolError) as exc_info:
        await file_operations.read_kb_document("kb://kb-denied/doc-1")

    assert exc_info.value.error_type == "NOT_FOUND"
    database_lookup.assert_not_awaited()


@pytest.mark.asyncio
async def test_read_kb_document_denies_sibling_owner_even_when_signed_binding_contains_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kb_id = "kb-sibling"
    user_id = canonical_test_user_id("auth0|reader")
    principal = authenticated_principal_fixture(
        user_id=user_id,
        tenant_name="syncly",
        runtime_provider="xplor",
        runtime_scope_path=({"provider": "xplor", "scopeType": "account", "scopeId": "account-1"},),
        runtime_context={
            "effectiveConfigDetail": {
                "provider": "xplor",
                "effectiveResourceBindings": [{"resourceType": "knowledge_base", "resourceId": kb_id}],
                "governedResourceTypes": ["knowledge_base"],
                "resourceDecisions": [],
            }
        },
    )
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="syncly",
        user_id=user_id,
        agent_id="agent-with-kbs",
        auth_principal=principal,
    )

    database = SimpleNamespace(get_knowledge_bases=AsyncMock(return_value=[kb_id]))
    monkeypatch.setattr(file_operations, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(file_operations, "runtime_resource_is_enabled", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        file_operations,
        "list_registered_knowledge_bases",
        AsyncMock(
            return_value=[
                SimpleNamespace(
                    id=kb_id,
                    owner_scope=SimpleNamespace(
                        provider="xplor",
                        scope_type="account",
                        scope_id="account-2",
                    ),
                )
            ]
        ),
    )
    document_lookup = AsyncMock(side_effect=AssertionError("must not inspect sibling documents"))
    monkeypatch.setattr(file_operations, "lookup_kb_document_reference", document_lookup)

    with pytest.raises(ToolError) as exc_info:
        await file_operations._read_kb_document(kb_id, "doc-1")

    assert exc_info.value.error_type == "NOT_FOUND"
    document_lookup.assert_not_awaited()


@pytest.mark.asyncio
async def test_read_kb_document_denies_scoped_owner_when_runtime_scope_is_omitted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kb_id = "kb-scoped"
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="syncly",
        user_id=canonical_test_user_id("auth0|admin"),
        is_tenant_admin=True,
        agent_id="agent-with-kbs",
    )
    database = SimpleNamespace(get_knowledge_bases=AsyncMock(return_value=[kb_id]))
    monkeypatch.setattr(file_operations, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(file_operations, "runtime_resource_is_enabled", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        file_operations,
        "list_registered_knowledge_bases",
        AsyncMock(
            return_value=[
                SimpleNamespace(
                    id=kb_id,
                    owner_scope=SimpleNamespace(
                        provider="xplor",
                        scope_type="account",
                        scope_id="downtown",
                    ),
                )
            ]
        ),
    )
    document_lookup = AsyncMock(side_effect=AssertionError("must not inspect a scoped document without scope"))
    monkeypatch.setattr(file_operations, "lookup_kb_document_reference", document_lookup)

    with pytest.raises(ToolError) as exc_info:
        await file_operations._read_kb_document(kb_id, "doc-1")

    assert exc_info.value.error_type == "NOT_FOUND"
    document_lookup.assert_not_awaited()


@pytest.mark.asyncio
async def test_read_kb_document_rejects_workspace_paths_before_lookup():
    with pytest.raises(ToolError, match="kb://<kb_id>/<document_id>"):
        await file_operations.read_kb_document("notes.txt")


@pytest.mark.asyncio
async def test_read_kb_document_surfaces_source_integrity_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    kb_id = "kb-source-object"
    document_id = "document-source-object"
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="syncly",
        user_id=canonical_test_user_id("auth0|reader"),
        agent_id="agent-with-kbs",
    )

    class _Database:
        async def get_knowledge_bases(self, _agent_id: str) -> list[str]:
            return [kb_id]

    async def _database() -> _Database:
        return _Database()

    async def _registered_kbs(**_kwargs):
        return [SimpleNamespace(id=kb_id)]

    async def _document_reference(**_kwargs):
        return {"document_id": document_id, "file_path": "report.md", "s3_key": "missing-key"}

    async def _missing_source(**_kwargs):
        raise KBSourceObjectIntegrityError(kb_id=kb_id, document_id=document_id, reason="missing_object")

    monkeypatch.setattr(file_operations, "get_database", _database)
    monkeypatch.setattr(file_operations, "list_registered_knowledge_bases", _registered_kbs)
    monkeypatch.setattr(file_operations, "can_read_knowledge_base", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(file_operations, "lookup_kb_document_reference", _document_reference)
    monkeypatch.setattr(file_operations, "read_kb_source_object", _missing_source)

    with pytest.raises(ToolError, match="Refresh or re-ingest"):
        await file_operations._read_kb_document(kb_id, document_id)


@pytest.mark.asyncio
async def test_read_kb_document_denies_managed_file_before_storage_read(monkeypatch: pytest.MonkeyPatch) -> None:
    kb_id = "kb-scoped"
    document_id = "doc-blocked"
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="syncly",
        user_id=canonical_test_user_id("auth0|reader"),
        agent_id="agent-with-kbs",
    )

    class _Database:
        async def get_knowledge_bases(self, _agent_id: str) -> list[str]:
            return [kb_id]

    monkeypatch.setattr(file_operations, "get_database", AsyncMock(return_value=_Database()))
    monkeypatch.setattr(
        file_operations,
        "list_registered_knowledge_bases",
        AsyncMock(return_value=[SimpleNamespace(id=kb_id)]),
    )
    monkeypatch.setattr(file_operations, "can_read_knowledge_base", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        file_operations,
        "lookup_kb_document_reference",
        AsyncMock(
            return_value={
                "document_id": document_id,
                "file_path": "blocked.md",
                "s3_key": "kb/blocked.md",
            }
        ),
    )
    monkeypatch.setattr(file_operations, "runtime_managed_file_is_enabled", lambda *_args, **_kwargs: False)
    storage_read = AsyncMock(side_effect=AssertionError("must not read scoped-off file"))
    monkeypatch.setattr(file_operations, "read_kb_source_object", storage_read)

    with pytest.raises(ToolError) as exc_info:
        await file_operations._read_kb_document(kb_id, document_id)

    assert exc_info.value.error_type == "NOT_FOUND"
    storage_read.assert_not_awaited()
