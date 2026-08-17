from __future__ import annotations

import pytest

from framework.context.tool_context import clear_context, set_knowledge_bases, set_tools
from framework.evals.context import fixture_prompt_catalog_scope
from framework.knowledge_bases import KnowledgeBase
from framework.prompts.block_registry import wrap_prompt_block
from framework.prompts.catalog_block import tools_enabled
from framework.prompts.resource_catalogs import render_knowledge_base_catalog
from prompts.dynamic.available_knowledge_bases.PROMPT import (
    _DOC_ACCESS_TOOLS,
    _knowledge_base_scope_key,
    render,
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
        render_knowledge_base_catalog(
            [KnowledgeBase(id="kb_1", name="Playbook", description="Escalation notes.")],
            include_doc_access=True,
        ),
    )

    assert rendered.count("<available_knowledge_bases>") == 1
    assert rendered.count("</available_knowledge_bases>") == 1
    assert "<knowledge_base_full_doc_access>" in rendered


def test_catalog_renders_each_canonical_id_name_and_description_once() -> None:
    rendered = render_knowledge_base_catalog(
        [
            KnowledgeBase(id="kb_ops", name="Operations", description="Current operating procedures."),
            KnowledgeBase(id="kb_legal", name="Legal", description="Approved legal policies."),
        ],
        include_doc_access=False,
    )

    for value in (
        "kb_ops",
        "Operations",
        "Current operating procedures.",
        "kb_legal",
        "Legal",
        "Approved legal policies.",
    ):
        assert rendered.count(value) == 1


def test_doc_access_lines_omitted_when_tools_not_bound() -> None:
    rendered = render_knowledge_base_catalog(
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

    assert "|retrieval,read_kb_document:enabled|" in enabled_key
    assert "|retrieval,read_kb_document:disabled|" in disabled_key
    assert enabled_key.endswith("|fixture:live")
    assert disabled_key.endswith("|fixture:live")
    assert enabled_key != disabled_key


@pytest.mark.asyncio
async def test_fixture_eval_catalog_renders_fixture_kbs_without_live_database(_clean_context) -> None:
    set_tools(["retrieval", "read_kb_document"])
    set_knowledge_bases(["kb-product-001"])

    with fixture_prompt_catalog_scope("core"):
        rendered = await render()

    assert "<id>kb-product-001</id>" in rendered
    assert "<name>Product Documentation</name>" in rendered
    assert "Legal and Compliance" not in rendered
    assert "kb://&lt;kb_id&gt;/&lt;document_id&gt;" not in rendered
    assert "kb://<kb_id>/<document_id>" in rendered
