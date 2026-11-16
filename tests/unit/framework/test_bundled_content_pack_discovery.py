"""Bundled content-pack discovery is generic and optional."""

from __future__ import annotations

from pathlib import Path

import pytest

import framework.content_paths as content_paths
from framework.prompts.block_registry import prompt_block_registry
from framework.prompts.discovery import discover_prompts


@pytest.fixture(autouse=True)
def _isolate_prompt_block_registry():
    snapshot = dict(prompt_block_registry._blocks)
    yield
    prompt_block_registry._blocks = snapshot


def test_bundled_content_pack_roots_empty_when_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(content_paths, "AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED", False)

    assert content_paths.bundled_pack_content_roots("prompts") == ()
    assert content_paths.bundled_pack_content_roots("mentions") == ()
    assert content_paths.bundled_pack_content_roots("entity_resolvers") == ()


def test_bundled_content_pack_discovers_arbitrary_pack(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    pack = tmp_path / "example"
    prompt_dir = pack / "prompts" / "dynamic" / "example_context"
    prompt_dir.mkdir(parents=True)
    (pack / "mentions").mkdir()
    (pack / "entity_resolvers").mkdir()
    (prompt_dir / "PROMPT.py").write_text(
        "from framework.prompts.block_registry import prompt_block\n"
        "@prompt_block(name='example_context', agents=['MainAgent'])\n"
        "async def render():\n"
        "    return 'example'\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(content_paths, "_bundled_content_pack_dirs", lambda: (pack,))

    assert content_paths.bundled_pack_content_roots("mentions") == (pack / "mentions",)
    assert content_paths.bundled_pack_content_roots("entity_resolvers") == (pack / "entity_resolvers",)
    assert content_paths.bundled_pack_content_roots("prompts") == (pack / "prompts",)

    result = discover_prompts(pack / "prompts")

    assert "example_context" in result.dynamic
    registration = prompt_block_registry.get_block("example_context")
    assert registration is not None
    assert registration.agents == ["MainAgent"]
