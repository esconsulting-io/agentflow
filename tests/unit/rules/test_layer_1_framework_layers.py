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
            "agentflow_core/__init__.py": "",
            "agentflow_core/cancellation.py": "",
            "agentflow_core/database/__init__.py": "",
            "agentflow_core/database/store.py": """
                from typing import TYPE_CHECKING

                from agentflow_core.database import other
                from agentflow_core import cancellation

                if TYPE_CHECKING:
                    from agentflow_core.services.thing import Thing

                def lazy():
                    import agentflow_core.services.other
            """,
            "agentflow_core/services/__init__.py": "",
            "agentflow_core/services/thing.py": "from ..database.store import lazy\n",
        },
    )
    edges = unit_edges(repo)
    assert set(edges) == {("database", "cancellation"), ("database", "services"), ("services", "database")}
    assert edges[("database", "services")] == {"agentflow_core/database/store.py": 8}


def test_upward_edges_and_mutual_pairs_are_reported_once_per_module_and_pair(tmp_path: Path) -> None:
    repo = _tree(
        tmp_path,
        {
            "agentflow_core/logging/__init__.py": "def get_logger(): ...\n",
            "agentflow_core/database/__init__.py": "",
            "agentflow_core/database/a.py": "def f():\n    from agentflow_core.services import x\n",
            "agentflow_core/database/b.py": "from agentflow_core.services import y\nfrom "
            "agentflow_core.services import z\n",
            "agentflow_core/services/__init__.py": (
                "from agentflow_core.database import a\nfrom agentflow_core.logging import get_logger\n"
            ),
        },
    )
    assert (tier_of("logging"), tier_of("database"), tier_of("services")) == ("foundation", "database", "services")
    layers = list(_LAYERS(repo))
    assert {(f.rule, f.key, f.path, f.line) for f in layers} == {
        (LAYERS_ID, "agentflow_core.database -> agentflow_core.services", "agentflow_core/database/a.py", 2),
        (LAYERS_ID, "agentflow_core.database -> agentflow_core.services", "agentflow_core/database/b.py", 1),
    }
    pairs = list(_PAIRS(repo))
    assert [(f.rule, f.key) for f in pairs] == [(PAIRS_ID, "agentflow_core.database <-> agentflow_core.services")]


def test_unknown_units_default_to_the_domain_tier() -> None:
    assert tier_of("knowledge") == "domain"
    assert tier_of("agents") == "orchestration"


def test_chat_orchestration_can_call_stores_but_stores_cannot_call_back(tmp_path: Path) -> None:
    repo = _tree(
        tmp_path,
        {
            "agentflow_core/agents/agent.py": "from agentflow_core.chat_runs import runtime\n",
            "agentflow_core/integrations/completion.py": "from agentflow_core.chat_runs import runtime\n",
            "agentflow_core/chat_runs/runtime.py": "from agentflow_core.services import conversations\n",
            "agentflow_core/services/conversations.py": "from agentflow_core.chat_runs import runtime\n",
        },
    )
    assert [finding.key for finding in _LAYERS(repo)] == ["agentflow_core.services -> agentflow_core.chat_runs"]
    assert [finding.key for finding in _PAIRS(repo)] == ["agentflow_core.chat_runs <-> agentflow_core.services"]
