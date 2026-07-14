import pytest

from framework.context.tool_context import clear_context, set_knowledge_bases
from framework.exceptions import ToolError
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


@pytest.mark.asyncio
async def test_read_kb_document_rejects_workspace_paths_before_lookup():
    with pytest.raises(ToolError, match="kb://<kb_id>/<document_id>"):
        await file_operations.read_kb_document("notes.txt")


@pytest.mark.asyncio
async def test_read_kb_document_reports_its_own_tool_name():
    with pytest.raises(ToolError) as exc_info:
        await file_operations.read_kb_document("kb://kb-1/doc-1")

    assert exc_info.value.tool_name == "read_kb_document"
