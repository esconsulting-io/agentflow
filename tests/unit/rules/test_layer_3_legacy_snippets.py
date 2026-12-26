from pathlib import Path

from rules.engine.core import collect
from rules.engine.repo import Repo
from rules.layer_3_legacy_snippets import RULE


def test_guides_report_copyable_fragments_with_source_lines_and_current_names(tmp_path: Path) -> None:
    guide = tmp_path / "docs/guides/extension.mdx"
    guide.parent.mkdir(parents=True)
    guide.write_text(
        """<Step title="Compose">
    ```python title="sample.py"
    from framework.extensions import …
    ```
</Step>
Start with `uvicorn main:app`.
"""
    )
    (tmp_path / "docs/operations.md").write_text("~~~sh\npython -m scripts.migrate_tenants\n~~~\n")
    assert [(f.path, f.line, f.message) for f in collect(Repo(tmp_path), [RULE])] == [
        ("docs/guides/extension.mdx", 3, "Replace framework.extensions with agentflow_core.extensions"),
        ("docs/guides/extension.mdx", 6, "Replace main:app with agentflow_core.main:app"),
        ("docs/operations.md", 2, "Replace scripts.migrate_tenants with agentflow_core.scripts.migrate_tenants"),
    ]


def test_examples_check_python_import_lists_and_other_launchers(tmp_path: Path) -> None:
    package = tmp_path / "examples/sample"
    package.mkdir(parents=True)
    (package / "entry.py").write_text(
        """import os, tools.billing as billing
from scripts import (
    af_rules,
    migrate_tenants,
)
provider = import_module("app.extension_api")
"""
    )
    (package / "start.sh").write_text("python scripts/migrate_tenants.py\n")
    assert [(f.line, f.message) for f in collect(Repo(tmp_path), [RULE])] == [
        (1, "Replace tools.billing with agentflow_core.bundled.tools.billing"),
        (4, "Replace scripts.migrate_tenants with agentflow_core.scripts.migrate_tenants"),
        (6, "Replace app.extension_api with agentflow_core.app.extension_api"),
        (1, "Replace scripts/migrate_tenants.py with agentflow_core/scripts/migrate_tenants.py"),
    ]


def test_history_prose_and_non_module_uses_are_allowed(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    for path in ("CHANGELOG.md", "release-history.mdx"):
        (docs / path).write_text("```python\nfrom framework.extensions import AgentFlowAPI\n```\n")
    (docs / "guide.md").write_text(
        """The old name was framework.extensions.
```python
from agentflow_core.extensions import AgentFlowAPI
from sample import tools
from scripts import af_rules
log(event="tools.started")
```
"""
    )
    assert collect(Repo(tmp_path), [RULE]) == []
