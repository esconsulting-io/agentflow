from __future__ import annotations

import pytest

from framework.context.tool_context import clear_context, set_tools
from framework.knowledge_bases import KnowledgeBase
from framework.prompts.block_registry import wrap_prompt_block
from framework.prompts.catalog_block import tools_enabled
from prompts.dynamic.available_knowledge_bases.PROMPT import (
    _DOC_ACCESS_TOOLS,
    _knowledge_base_scope_key,
    _render_xml,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.fixture
def _clean_context():
    clear_context()
    yield
    clear_context()


def test_available_knowledge_bases_renders_one_wrapper() -> None:
    rendered = wrap_prompt_block(
        "available_knowledge_bases",
        _render_xml(
            [KnowledgeBase(id="kb_1", name="Playbook", description="Escalation notes.")],
            include_doc_access=True,
        ),
    )

    assert rendered.count("<available_knowledge_bases>") == 1
    assert rendered.count("</available_knowledge_bases>") == 1
    assert "<knowledge_base_full_doc_access>" in rendered


def test_doc_access_lines_omitted_when_tools_not_bound() -> None:
    rendered = _render_xml(
        [KnowledgeBase(id="kb_1", name="Playbook", description="Escalation notes.")],
        include_doc_access=False,
    )

    # The KB list itself remains legitimate context; only the retrieval/read_kb_document
    # call instructions are gated out.
    assert "<id>kb_1</id>" in rendered
    assert "<knowledge_base_full_doc_access>" not in rendered
    assert "read_kb_document" not in rendered


def test_doc_access_gate_reads_bound_tool_contextvar(_clean_context) -> None:
    assert tools_enabled(*_DOC_ACCESS_TOOLS) is True  # unbound catalog
    set_tools(["retrieval", "read_kb_document"])
    assert tools_enabled(*_DOC_ACCESS_TOOLS) is True
    set_tools(["retrieval"])
    assert tools_enabled(*_DOC_ACCESS_TOOLS) is False
    set_tools([])
    assert tools_enabled(*_DOC_ACCESS_TOOLS) is False


def test_scope_key_separates_doc_access_states(_clean_context) -> None:
    set_tools(["retrieval", "read_kb_document"])
    enabled_key = _knowledge_base_scope_key()
    set_tools(["retrieval"])
    disabled_key = _knowledge_base_scope_key()

    assert enabled_key.endswith("|retrieval,read_kb_document:enabled")
    assert disabled_key.endswith("|retrieval,read_kb_document:disabled")
    assert enabled_key != disabled_key
