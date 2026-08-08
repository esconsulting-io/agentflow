"""Bundled content packs under ``content_packs/`` load generically: the
framework hardcodes no pack name. With packs enabled the Syncly pack's prompt
blocks, mentions, and entity resolvers are discovered; with
``AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED=false`` (the standalone/fork path)
none are, and a fork with no ``content_packs/`` loads nothing."""

from __future__ import annotations

import pytest

from config.settings import MAIN_AGENT_NAME
import framework.content_paths as content_paths
from framework.prompts.block_registry import prompt_block_registry
from framework.prompts.discovery import discover_prompts

_PACK_BLOCK_AGENTS = {
    "crm_context": [MAIN_AGENT_NAME, "RecordsAgent"],
    "crm_field_mappings": ["RecordsAgent"],
    "slack_integration_status": [MAIN_AGENT_NAME, "SlackAgent"],
    "tasks_overview": [MAIN_AGENT_NAME, "TasksAgent"],
}


@pytest.fixture(autouse=True)
def _isolate_prompt_block_registry():
    snapshot = dict(prompt_block_registry._blocks)
    yield
    prompt_block_registry._blocks = snapshot


def test_bundled_content_pack_roots_empty_when_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(content_paths, "AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED", False)

    assert content_paths.bundled_content_pack_prompt_roots() == []
    assert content_paths.bundled_content_pack_mention_roots() == []
    assert content_paths.bundled_content_pack_entity_resolver_roots() == []


def test_bundled_content_pack_discovers_syncly_content_when_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(content_paths, "AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED", True)

    # Mentions and entity resolvers are discovered generically from the pack.
    assert any(
        root.match("content_packs/syncly/mentions") for root in content_paths.bundled_content_pack_mention_roots()
    )
    assert any(
        root.match("content_packs/syncly/entity_resolvers")
        for root in content_paths.bundled_content_pack_entity_resolver_roots()
    )

    prompt_roots = content_paths.bundled_content_pack_prompt_roots()
    assert any(root.match("content_packs/syncly/prompts") for root in prompt_roots)

    result = discover_prompts(next(root for root in prompt_roots if root.match("content_packs/syncly/prompts")))

    for block_id, expected_agents in _PACK_BLOCK_AGENTS.items():
        assert block_id in result.dynamic
        registration = prompt_block_registry.get_block(block_id)
        assert registration is not None
        assert registration.agents == expected_agents
