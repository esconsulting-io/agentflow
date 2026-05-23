import pytest

from framework.context.tool_context import clear_context, set_full_context, set_knowledge_bases
from framework.exceptions import ToolError
from tools.basic import file_operations

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def reset_tool_context():
    clear_context()
    yield
    clear_context()


@pytest.mark.asyncio
async def test_read_file_empty_run_scope_disables_kb_documents():
    set_full_context(
        bearer_token=None,
        tenant_id="syncly",
        user_id="auth0|reader",
        agent_id="agent-with-kbs",
    )
    set_knowledge_bases([])

    with pytest.raises(ToolError) as exc_info:
        await file_operations._read_kb_document("kb-1", "doc-1")

    assert "KB document not found" in str(exc_info.value)
