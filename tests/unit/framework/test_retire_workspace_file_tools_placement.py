"""Where migration 0264 places the KB catalog block in a custom prompt composition."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType


def _revision() -> ModuleType:
    path = Path("agentflow_core/migrations/versions/0278_retire_workspace_file_tools.py")
    spec = importlib.util.spec_from_file_location("revision_0264", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_block_without_an_active_row_does_not_abort_the_migration() -> None:
    revision = _revision()

    placed = revision._with_kb_catalog(
        ["intro", "deleted_block", "closing_reminder"], {"intro": 0, "closing_reminder": 3}
    )

    assert placed == ["intro", "deleted_block", "available_knowledge_bases", "closing_reminder"]


def test_the_catalog_sits_beside_its_sibling_catalogs() -> None:
    revision = _revision()

    assert revision._with_kb_catalog(["intro", "available_artifacts", "available_skills"], {}) == [
        "intro",
        "available_artifacts",
        "available_knowledge_bases",
        "available_skills",
    ]
