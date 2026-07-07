from __future__ import annotations

import pytest

from framework.knowledge_bases import KnowledgeBase
from framework.prompts.block_registry import wrap_prompt_block
from prompts.dynamic.available_knowledge_bases.PROMPT import _render_xml

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_available_knowledge_bases_renders_one_wrapper() -> None:
    rendered = wrap_prompt_block(
        "available_knowledge_bases",
        _render_xml([KnowledgeBase(id="kb_1", name="Playbook", description="Escalation notes.")]),
    )

    assert rendered.count("<available_knowledge_bases>") == 1
    assert rendered.count("</available_knowledge_bases>") == 1
    assert "<knowledge_base_full_doc_access>" in rendered
