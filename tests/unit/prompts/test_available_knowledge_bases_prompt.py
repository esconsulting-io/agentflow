from __future__ import annotations

from xml.etree import ElementTree

import pytest

from agentflow_core.context.tool_context import set_knowledge_bases, set_tools
from agentflow_core.evals.context import eval_environment_prompt_catalog_scope
from agentflow_core.knowledge.catalog import KnowledgeBaseCatalogEntry
from agentflow_core.prompts.block_registry import wrap_prompt_block
from agentflow_core.prompts.builtins.dynamic.available_knowledge_bases.PROMPT import (
    _DOC_ACCESS_TOOLS,
    _knowledge_base_scope_key,
    render,
)
from agentflow_core.prompts.catalog_block import tools_available
from agentflow_core.prompts.errors import PromptBlockEmpty
from agentflow_core.prompts.resource_catalogs import render_knowledge_base_catalog
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id, set_full_context_fixture


def test_available_knowledge_bases_renders_one_wrapper() -> None:
    rendered = wrap_prompt_block(
        "available_knowledge_bases",
        render_knowledge_base_catalog(
            [KnowledgeBaseCatalogEntry(id="kb_1", name="Playbook", description="Escalation notes.")],
            include_doc_access=True,
        ),
    )

    assert rendered.count("<available_knowledge_bases>") == 1
    assert rendered.count("</available_knowledge_bases>") == 1
    assert "<knowledge_base_full_doc_access>" in rendered
    root = ElementTree.fromstring(rendered)
    assert root.find("instructions") is not None


def test_catalog_renders_each_canonical_id_name_and_description_once() -> None:
    rendered = render_knowledge_base_catalog(
        [
            KnowledgeBaseCatalogEntry(id="kb_ops", name="Operations", description="Current operating procedures."),
            KnowledgeBaseCatalogEntry(id="kb_legal", name="Legal", description="Approved legal policies."),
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
        [KnowledgeBaseCatalogEntry(id="kb_1", name="Playbook", description="Escalation notes.")],
        include_doc_access=False,
    )

    # The KB list itself remains legitimate context; only the retrieval/read_kb_document
    # call instructions are gated out.
    assert "<id>kb_1</id>" in rendered
    assert "<knowledge_base_full_doc_access>" not in rendered
    assert "read_kb_document" not in rendered
    assert "kb_document" not in rendered


def test_doc_access_gate_reads_bound_tool_contextvar(cleared_request_context) -> None:
    assert tools_available(*_DOC_ACCESS_TOOLS) is False  # unbound catalog
    set_tools(["retrieval", "read_kb_document"])
    assert tools_available(*_DOC_ACCESS_TOOLS) is True
    set_tools(["retrieval"])
    assert tools_available(*_DOC_ACCESS_TOOLS) is False
    set_tools([])
    assert tools_available(*_DOC_ACCESS_TOOLS) is False


def test_scope_key_separates_doc_access_states(cleared_request_context) -> None:
    set_tools(["retrieval", "read_kb_document"])
    enabled_key = _knowledge_base_scope_key()
    set_tools(["retrieval"])
    disabled_key = _knowledge_base_scope_key()

    assert "|retrieval,read_kb_document:available|" in enabled_key
    assert "|retrieval,read_kb_document:unavailable|" in disabled_key
    assert enabled_key.endswith("|eval-environment:live")
    assert disabled_key.endswith("|eval-environment:live")
    assert enabled_key != disabled_key


async def test_eval_environment_catalog_renders_environment_kbs_without_live_database(cleared_request_context) -> None:
    set_tools(["retrieval", "read_kb_document"])
    set_knowledge_bases(["kb-product-001"])

    with eval_environment_prompt_catalog_scope("generic"):
        rendered = await render()

    assert "<id>kb-product-001</id>" in rendered
    assert "<name>Product Documentation</name>" in rendered
    entry = ElementTree.fromstring(
        "<knowledge_base>"
        + rendered.split("<knowledge_base>", 1)[1].split("</knowledge_base>", 1)[0]
        + "</knowledge_base>"
    )
    assert {child.tag for child in entry} == {"id", "name", "description"}
    assert "Legal and Compliance" not in rendered
    root = ElementTree.fromstring(wrap_prompt_block("available_knowledge_bases", rendered))
    doc_access = root.findtext("knowledge_base_full_doc_access")
    assert doc_access is not None
    assert "read_kb_document" in doc_access


@pytest.mark.parametrize("eval_environment", ["generic", "demo", "tool_selection"])
async def test_prompt_catalog_omits_kb_guidance_for_no_assigned_kbs(
    cleared_request_context, eval_environment: str
) -> None:
    set_tools(["retrieval", "read_kb_document"])
    set_knowledge_bases([])

    with eval_environment_prompt_catalog_scope(eval_environment), pytest.raises(PromptBlockEmpty):
        await render()

    with pytest.raises(PromptBlockEmpty):
        render_knowledge_base_catalog([], include_doc_access=True)


async def test_prompt_catalog_omits_all_kbs_for_signed_empty_projection(cleared_request_context) -> None:
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|admin"),
        tenant_name="contoso",
        runtime_provider="external",
        runtime_scope_path=[{"provider": "external", "scopeType": "account", "scopeId": "account-1"}],
        runtime_effective_config={},
        runtime_context={
            "effectiveConfigDetail": {
                "effectiveResourceBindings": [],
                "governedResourceTypes": ["knowledge_base"],
                "resourceDecisions": [],
            }
        },
    )
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="contoso",
        user_id=principal.user_id,
        is_tenant_admin=True,
        agent_id="agent-with-kbs",
        auth_principal=principal,
    )

    with eval_environment_prompt_catalog_scope("generic"), pytest.raises(PromptBlockEmpty):
        await render()
