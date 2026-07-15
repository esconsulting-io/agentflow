"""The blocks-only teardown must preserve the legacy import render contract.

Legacy prompt imports materialize into ``legacy_system_prompt`` /
``legacy_custom_instructions`` blocks. Those keep the byte-exact rendering of
the free-text fields they replaced — a system prompt as raw text, custom
instructions inside a ``<custom_instructions>`` wrapper — so dropping the
``origin_key`` provenance column does not silently rewrite tenant prompts.
"""

from __future__ import annotations

import pytest

from framework.prompts.builder.prompt_builder import PromptBuilder

pytestmark = pytest.mark.unit


def _render_single_block(block_id: str, content: str) -> str:
    builder = PromptBuilder(agent_name="default")
    builder.add_db_static_blocks({block_id: {"type": "static", "content": content}})
    builder.set_enabled_blocks([block_id])
    return builder.build().prompt


def test_legacy_system_prompt_block_renders_raw() -> None:
    prompt = _render_single_block("legacy_system_prompt", "You are a raw legacy prompt.")
    assert "You are a raw legacy prompt." in prompt
    assert "<legacy_system_prompt>" not in prompt


def test_legacy_custom_instructions_render_under_custom_instructions_wrapper() -> None:
    prompt = _render_single_block("legacy_custom_instructions", "Answer in one sentence.")
    assert "<custom_instructions>" in prompt
    assert "Answer in one sentence." in prompt
    assert "<legacy_custom_instructions>" not in prompt


def test_ordinary_block_renders_under_its_own_id() -> None:
    prompt = _render_single_block("worker_context", "Do the work.")
    assert "<worker_context>" in prompt
    assert "Do the work." in prompt
