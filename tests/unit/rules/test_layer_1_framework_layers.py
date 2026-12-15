from __future__ import annotations

from pathlib import Path
import textwrap

from rules.engine.repo import Repo
from rules.layer_1_framework_layers import LAYERS_ID, PAIRS_ID, RULES, tier_of, unit_edges

_LAYERS, _PAIRS = (rule.detector.run for rule in RULES)  # type: ignore[union-attr]


def _tree(root: Path, files: dict[str, str]) -> Repo:
    for relative, source in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(source), encoding="utf-8")
    return Repo(root)


def test_units_are_direct_children_and_every_import_kind_counts(tmp_path: Path) -> None:
    repo = _tree(
        tmp_path,
        {
            "framework/__init__.py": "",
            "framework/cancellation.py": "",
            "framework/database/__init__.py": "",
            "framework/database/store.py": """
                from typing import TYPE_CHECKING

                from framework.database import other
                from framework import cancellation

                if TYPE_CHECKING:
                    from framework.services.thing import Thing

                def lazy():
                    import framework.services.other
            """,
            "framework/services/__init__.py": "",
            "framework/services/thing.py": "from ..database.store import lazy\n",
        },
    )
    edges = unit_edges(repo)
    assert set(edges) == {("database", "cancellation"), ("database", "services"), ("services", "database")}
    assert edges[("database", "services")] == {"framework/database/store.py": 8}


def test_upward_edges_and_mutual_pairs_are_reported_once_per_module_and_pair(tmp_path: Path) -> None:
    repo = _tree(
        tmp_path,
        {
            "framework/logging/__init__.py": "def get_logger(): ...\n",
            "framework/database/__init__.py": "",
            "framework/database/a.py": "def f():\n    from framework.services import x\n",
            "framework/database/b.py": "from framework.services import y\nfrom framework.services import z\n",
            "framework/services/__init__.py": (
                "from framework.database import a\nfrom framework.logging import get_logger\n"
            ),
        },
    )
    assert (tier_of("logging"), tier_of("database"), tier_of("services")) == ("foundation", "database", "services")
    layers = list(_LAYERS(repo))
    assert {(f.rule, f.key, f.path, f.line) for f in layers} == {
        (LAYERS_ID, "framework.database -> framework.services", "framework/database/a.py", 2),
        (LAYERS_ID, "framework.database -> framework.services", "framework/database/b.py", 1),
    }
    pairs = list(_PAIRS(repo))
    assert [(f.rule, f.key) for f in pairs] == [(PAIRS_ID, "framework.database <-> framework.services")]


def test_unknown_units_default_to_the_domain_tier() -> None:
    assert tier_of("knowledge") == "domain"
    assert tier_of("agents") == "orchestration"


def test_chat_orchestration_can_call_stores_but_stores_cannot_call_back(tmp_path: Path) -> None:
    repo = _tree(
        tmp_path,
        {
            "framework/agents/agent.py": "from framework.chat_runs import runtime\n",
            "framework/integrations/completion.py": "from framework.chat_runs import runtime\n",
            "framework/chat_runs/runtime.py": "from framework.services import conversations\n",
            "framework/services/conversations.py": "from framework.chat_runs import runtime\n",
        },
    )
    assert [finding.key for finding in _LAYERS(repo)] == ["framework.services -> framework.chat_runs"]
    assert [finding.key for finding in _PAIRS(repo)] == ["framework.chat_runs <-> framework.services"]
