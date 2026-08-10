from types import SimpleNamespace

import pytest

from framework.context.tool_context import clear_context, set_knowledge_bases
from framework.exceptions import ToolError
from framework.knowledge.kb_source_objects import KBSourceObjectIntegrityError
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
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
