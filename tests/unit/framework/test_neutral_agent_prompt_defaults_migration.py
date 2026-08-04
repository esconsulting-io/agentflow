from __future__ import annotations

import importlib
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit


def _module():
    return importlib.import_module("migrations.versions.0171_neutral_agent_prompt_defaults")


def _row(
    row_id: str,
    name: str,
    owner_agent_id: str | None,
    *,
    body: str = "Authored body",
    description: str = "Authored description",
) -> dict[str, object]:
    return {
        "id": row_id,
        "name": name,
        "owner_agent_id": owner_agent_id,
        "description": description,
        "message": "system",
        "type": "static",
        "mode": "cached",
        "scope": "conversation",
        "tags": [],
        "order": 25,
        "ttl": None,
        "body": body,
        "enabled": True,
    }


def _released_context_row(row_id: str, owner_agent_id: str) -> dict[str, object]:
    source = Path("tests/fixtures/prompts/sub_agent_context_latest.md").read_text()
    _opening, frontmatter, raw_body = source.split("---", 2)
    return _row(
        row_id,
        "sub_agent_context",
        owner_agent_id,
        body=raw_body.lstrip("\n").rstrip(),
        description=yaml.safe_load(frontmatter)["description"],
    )


def test_migration_is_single_head_successor_and_pins_all_released_fingerprints() -> None:
    module = _module()

    assert module.revision == "0171_neutral_agent_prompt_defaults"
    assert module.down_revision == "0170_goal_drift_flagged_event"
    assert len(module._RELEASED_SUB_AGENT_CONTEXT_FINGERPRINTS) == 11
    assert len(module._RELEASED_SUB_AGENT_OVERVIEW_FINGERPRINTS) == 11
    assert (
        module._prompt_block_fingerprint(_released_context_row("sub", "agent-a"))
        in module._RELEASED_SUB_AGENT_CONTEXT_FINGERPRINTS
    )


def test_plan_retires_released_overview_but_preserves_edited_copy(monkeypatch) -> None:
    module = _module()
    released = _row("released", "sub_agents_overview", "agent-a", body="Released overview")
    edited = _row("edited", "sub_agents_overview", "agent-b", body="Tenant-authored delegation guidance")
    monkeypatch.setattr(
        module,
        "_RELEASED_SUB_AGENT_OVERVIEW_FINGERPRINTS",
        {module._prompt_block_fingerprint(released)},
    )

    block_changes, config_changes = module._plan_migration(
        [released, edited],
        [
            {"id": "config-a", "agent_id": "agent-a", "block_ids": ["sub_agents_overview"]},
            {"id": "config-b", "agent_id": "agent-b", "block_ids": ["sub_agents_overview"]},
        ],
    )

    assert block_changes == {"released": None}
    assert config_changes == {"config-a": []}


def test_plan_removes_released_context_and_preserves_edited_context_as_instructions() -> None:
    module = _module()
    rows = [
        _row("core-a", "instructions", "agent-a"),
        _released_context_row("context-a", "agent-a"),
        _row("core-b", "instructions", "agent-b"),
        _row("context-b", "sub_agent_context", "agent-b", body="Tenant-authored worker guidance"),
    ]
    configs = [
        {"id": "config-a", "agent_id": "agent-a", "block_ids": ["instructions", "sub_agent_context"]},
        {"id": "config-b", "agent_id": "agent-b", "block_ids": ["instructions", "sub_agent_context"]},
    ]

    block_changes, config_changes = module._plan_migration(rows, configs)

    assert block_changes == {
        "core-a": "execution_protocol",
        "context-a": None,
        "core-b": "execution_protocol",
        "context-b": "instructions",
    }
    assert config_changes == {
        "config-a": ["execution_protocol"],
        "config-b": ["execution_protocol", "instructions"],
    }


def test_plan_renames_shared_legacy_instructions_referenced_by_agent_configs() -> None:
    block_changes, config_changes = _module()._plan_migration(
        [_row("shared", "instructions", None)],
        [{"id": "config-a", "agent_id": "agent-a", "block_ids": ["instructions"]}],
    )

    assert block_changes == {"shared": "execution_protocol"}
    assert config_changes == {"config-a": ["execution_protocol"]}


def test_description_only_edits_do_not_preserve_runtime_owned_delegation_guidance(monkeypatch) -> None:
    module = _module()
    released = _row("released", "sub_agent_context", "agent-a", body="Released guidance")
    description_edit = {**released, "description": "Edited library summary"}
    monkeypatch.setattr(
        module,
        "_RELEASED_SUB_AGENT_CONTEXT_FINGERPRINTS",
        {module._prompt_block_fingerprint(released)},
    )

    block_changes, config_changes = module._plan_migration(
        [description_edit],
        [{"id": "config-a", "agent_id": "agent-a", "block_ids": ["sub_agent_context"]}],
    )

    assert block_changes == {"released": None}
    assert config_changes == {"config-a": []}


@pytest.mark.parametrize(
    ("rows", "configs", "error"),
    [
        (
            [_row("old", "instructions", "agent-a"), _row("new", "execution_protocol", "agent-a")],
            [],
            "rename collision",
        ),
        (
            [_row("old", "instructions", None), _row("new", "execution_protocol", None)],
            [],
            "rename collision",
        ),
        (
            [],
            [{"id": "bad", "agent_id": "agent-a", "block_ids": ["role", "role"]}],
            "contains duplicates",
        ),
        (
            [],
            [{"id": "invalid", "agent_id": "agent-a", "block_ids": [" role "]}],
            "invalid block id",
        ),
        (
            [],
            [{"id": "missing", "agent_id": "agent-a", "block_ids": ["sub_agent_context"]}],
            "without an active snapshot",
        ),
    ],
)
def test_plan_fails_before_writes_on_collisions_and_malformed_configs(rows, configs, error) -> None:
    with pytest.raises(RuntimeError, match=error):
        _module()._plan_migration(rows, configs)
