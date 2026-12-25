from pathlib import Path

from rules import layer_1_import_layering as rule
from rules.engine.repo import Repo


def _tree(root: Path, files: dict[str, str]) -> Repo:
    for package in (
        "agentflow_core",
        "agentflow_core/app",
        "agentflow_core/bundled/tools",
        "agentflow_core/bundled/agents",
    ):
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
            "agentflow_core/app/routes.py": "",
            "agentflow_core/app/jobs.py": "",
            "agentflow_core/app/extra.py": "",
            "agentflow_core/bridge.py": "import os\n\ndef run():\n    import agentflow_core.app.routes\n",
            "agentflow_core/via_content.py": "from agentflow_core.bundled.agents.x import y\n",
            "agentflow_core/bundled/agents/x.py": "import agentflow_core.app.extra\n",
            "agentflow_core/bundled/tools/loader.py": "import importlib\n"
            "importlib.import_module('agentflow_core.app.jobs')\n",
            "tests/test_app.py": "import agentflow_core.app.routes\n",
        },
    )

    findings = list(rule._app_dependency(repo))

    assert [(f.key, f.path, f.line, f.message) for f in findings] == [
        ("agentflow_core.app", "agentflow_core/bridge.py", 4, "agentflow_core.bridge -> agentflow_core.app"),
        (
            "agentflow_core.app.extra",
            "agentflow_core/bundled/agents/x.py",
            1,
            "agentflow_core.via_content -> agentflow_core.bundled.agents.x -> agentflow_core.app.extra",
        ),
        (
            "agentflow_core.app.jobs",
            "agentflow_core/bundled/tools/loader.py",
            2,
            "agentflow_core.bundled.tools.loader -> agentflow_core.app.jobs",
        ),
        (
            "agentflow_core.app.routes",
            "agentflow_core/bridge.py",
            4,
            "agentflow_core.bridge -> agentflow_core.app.routes",
        ),
    ]


def test_framework_imports_of_content_are_keyed_by_the_most_specific_edge(tmp_path: Path) -> None:
    repo = _tree(
        tmp_path,
        {
            "agentflow_core/bundled/tools/research/__init__.py": "",
            "agentflow_core/bundled/tools/research/search.py": "",
            "agentflow_core/bundled/agents/main.py": "",
            "agentflow_core/adapter.py": "from agentflow_core.bundled.tools.research import search\n",
            "agentflow_core/lazy.py": "def load():\n    import agentflow_core.bundled.agents.main\n",
            "agentflow_core/ok.py": "from agentflow_core.adapter import x\n",
            "agentflow_core/bundled/tools/peer.py": "import agentflow_core.bundled.agents.main\n",
        },
    )

    findings = list(rule._bundled_content(repo))

    assert sorted((f.key, f.path, f.line) for f in findings) == [
        ("agentflow_core.adapter -> agentflow_core.bundled.tools.research.search", "agentflow_core/adapter.py", 1),
        ("agentflow_core.lazy -> agentflow_core.bundled.agents.main", "agentflow_core/lazy.py", 2),
    ]
