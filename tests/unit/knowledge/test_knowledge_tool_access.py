import pytest

from agentflow_core.knowledge.tool_access import validate_retrieval_tool_access


def test_explicit_kb_selection_requires_search_access():
    with pytest.raises(ValueError, match="require the retrieval tool"):
        validate_retrieval_tool_access(["kb-1"], set())
    validate_retrieval_tool_access([], set())
    validate_retrieval_tool_access(["kb-1"], {"retrieval"})
