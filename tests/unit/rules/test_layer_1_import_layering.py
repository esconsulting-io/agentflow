import json
from pathlib import Path

from rules import layer_1_import_layering as rule
from rules.engine.repo import Repo

ROOT = Path(__file__).resolve().parents[3]


def _tree(root: Path, files: dict[str, str]) -> Repo:
    for package in ("app", "framework", "tools", "agents"):
        (root / package).mkdir(parents=True, exist_ok=True)
        (root / package / "__init__.py").write_text("", encoding="utf-8")
    for path, text in files.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return Repo(root)


def test_lower_layers_reaching_app_are_reported_once_per_app_module_with_the_chain(tmp_path: Path) -> None:
    repo = _tree(
        tmp_path,
        {
            "app/routes.py": "",
            "app/jobs.py": "",
            "app/extra.py": "",
            "framework/bridge.py": "import os\n\ndef run():\n    import app.routes\n",
            "framework/via_content.py": "from agents.x import y\n",
            "agents/x.py": "import app.extra\n",
            "tools/loader.py": "import importlib\nimportlib.import_module('app.jobs')\n",
            "tests/test_app.py": "import app.routes\n",
        },
    )

    findings = list(rule._app_dependency(repo))

    assert [(f.key, f.path, f.line, f.message) for f in findings] == [
        ("app", "framework/bridge.py", 4, "framework.bridge -> app"),
        ("app.extra", "agents/x.py", 1, "framework.via_content -> agents.x -> app.extra"),
        ("app.jobs", "tools/loader.py", 2, "tools.loader -> app.jobs"),
        ("app.routes", "framework/bridge.py", 4, "framework.bridge -> app.routes"),
    ]


def test_framework_imports_of_content_are_keyed_by_the_most_specific_edge(tmp_path: Path) -> None:
    repo = _tree(
        tmp_path,
        {
            "tools/research/__init__.py": "",
            "tools/research/search.py": "",
            "agents/main.py": "",
            "framework/adapter.py": "from tools.research import search\n",
            "framework/lazy.py": "def load():\n    import agents.main\n",
            "framework/ok.py": "from framework.adapter import x\n",
            "tools/peer.py": "import agents.main\n",
        },
    )

    findings = list(rule._bundled_content(repo))

    assert sorted((f.key, f.path, f.line) for f in findings) == [
        ("framework.adapter -> tools.research.search", "framework/adapter.py", 1),
        ("framework.lazy -> agents.main", "framework/lazy.py", 2),
    ]


def test_every_baselined_content_edge_has_a_reviewed_reason_and_no_reason_is_stale() -> None:
    baseline = json.loads((ROOT / "verification/rules_baseline.json").read_text(encoding="utf-8"))["rules"]

    assert set(baseline.get(rule.CONTENT_ID, {})) == set(rule.REASONS)
    assert all(reason.strip() for reason in rule.REASONS.values())
