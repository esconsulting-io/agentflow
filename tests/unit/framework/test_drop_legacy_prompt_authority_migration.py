"""Pin the blocks-only teardown migration and its fail-loud data guard."""

from __future__ import annotations

import importlib
from typing import Any

import pytest
from sqlalchemy import create_engine

pytestmark = pytest.mark.unit


def _load_migration_module():
    return importlib.reload(importlib.import_module("migrations.versions.0135_drop_legacy_prompt_authority"))


class _ConnectionOp:
    def __init__(self, conn: Any) -> None:
        self._conn = conn

    def get_bind(self) -> Any:
        return self._conn


def _make_agents_table(conn: Any) -> None:
    conn.exec_driver_sql(
        """
        CREATE TABLE agents (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            is_active BOOLEAN NOT NULL,
            prompt_authority TEXT NOT NULL,
            system_prompt TEXT,
            custom_instructions TEXT
        )
        """
    )


def _insert(conn: Any, *, id: str, is_active: bool, authority: str, system_prompt=None, custom=None) -> None:
    conn.exec_driver_sql(
        "INSERT INTO agents (id, name, is_active, prompt_authority, system_prompt, custom_instructions) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (id, id, 1 if is_active else 0, authority, system_prompt, custom),
    )


def test_revision_chain_targets_current_head() -> None:
    module = _load_migration_module()
    assert module.revision == "0135_drop_legacy_prompt_authority"
    assert module.down_revision == "0134_collapse_artifact_canvas_display_mode"


def test_guard_passes_when_all_active_agents_are_on_blocks(monkeypatch) -> None:
    module = _load_migration_module()
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        _make_agents_table(conn)
        # Fully materialized active agents.
        _insert(conn, id="a", is_active=True, authority="blocks")
        _insert(conn, id="b", is_active=True, authority="blocks")
        # An inactive (soft-deleted) legacy agent is intentionally exempt.
        _insert(conn, id="stale", is_active=False, authority="legacy", system_prompt="old prompt")
        monkeypatch.setattr(module, "op", _ConnectionOp(conn))
        # Does not raise.
        module._guard_no_unmaterialized_legacy_content()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"authority": "legacy"},
        {"authority": "blocks", "system_prompt": "leftover"},
        {"authority": "blocks", "custom": "leftover"},
    ],
)
def test_guard_raises_when_active_agent_holds_legacy_content(monkeypatch, kwargs) -> None:
    module = _load_migration_module()
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        _make_agents_table(conn)
        _insert(conn, id="ok", is_active=True, authority="blocks")
        _insert(conn, id="bad", is_active=True, **kwargs)
        monkeypatch.setattr(module, "op", _ConnectionOp(conn))
        with pytest.raises(RuntimeError, match="un-materialized legacy prompt content"):
            module._guard_no_unmaterialized_legacy_content()
