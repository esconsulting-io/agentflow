"""LAYER-3: the extension API is explicit and versioned, and extension-facing code imports only its public roots.

The checks are ``snapshot_problems``, ``public_import_problems`` and ``private_reexports`` in
``scripts/check_extension_api.py``. The script keeps ``--update``, which records an additive surface change in
``verification/extension_api_v1.json`` and refuses a breaking one unless ``EXTENSION_API_VERSION`` was bumped.
"""

from __future__ import annotations

from collections.abc import Iterator

from rules.engine.api import Finding, Rule, Scope, Script
from rules.engine.repo import Repo
from scripts import check_extension_api as api

SNAPSHOT_ID = "LAYER-3/api-snapshot"
PUBLIC_IMPORTS_ID = "LAYER-3/public-imports"
PRIVATE_REEXPORT_ID = "LAYER-3/private-reexport"
SNAPSHOT = "verification/extension_api_v1.json"


def run_snapshot(repo: Repo) -> Iterator[Finding]:
    for problem in api.snapshot_problems(repo.root / SNAPSHOT):
        yield Finding(SNAPSHOT_ID, SNAPSHOT, 0, problem, key=problem)


def run_public_imports(repo: Repo) -> Iterator[Finding]:
    for path, line, message in api.public_import_problems(repo.root):
        yield Finding(PUBLIC_IMPORTS_ID, path, line, message)


def run_private_reexports(repo: Repo) -> Iterator[Finding]:  # noqa: ARG001 - public roots resolve by import
    for path, line, module in api.private_reexports():
        yield Finding(PRIVATE_REEXPORT_ID, path, line, f"{module} is private")


RULES = [
    Rule(
        id=SNAPSHOT_ID,
        title="public extension API differs from its snapshot",
        detector=Script(run_snapshot),
        mode="block",
        waivers="none",
        scope=Scope(
            include=(
                "agentflow_core/extensions/**",
                "agentflow_core/app/extension_api.py",
                "agentflow_core/app/extension_artifacts.py",
            )
        ),
        fix=(
            f"{api.SNAPSHOT_FIX[0].upper()}{api.SNAPSHOT_FIX[1:]} A breaking change (removed name, changed kind, "
            "removed or newly required parameter) needs a major EXTENSION_API_VERSION bump in "
            "agentflow_core/content_sources/descriptors.py and a consumer migration in docs/extension-api.md."
        ),
        example=SNAPSHOT,
        rationale=(
            "Extensions pin a Core version and call its public roots. An unreviewed change to that surface breaks "
            "installed extensions on upgrade; the snapshot makes every change a reviewed diff (CODEOWNERS)."
        ),
    ),
    Rule(
        id=PUBLIC_IMPORTS_ID,
        title="example or extension doc imports a non-public first-party module",
        detector=Script(run_public_imports),
        mode="block",
        waivers="none",
        scope=Scope(include=("examples/**", "docs/**", "*.md"), suffixes=(".py", ".md")),
        fix=api.PUBLIC_IMPORTS_FIX,
        example="examples/hello_extension/",
        rationale=(
            "Authors copy what examples and docs show. An example importing Core internals teaches extensions to "
            "depend on modules that change without notice."
        ),
    ),
    Rule(
        id=PRIVATE_REEXPORT_ID,
        title="public extension root imports a private module or name",
        detector=Script(run_private_reexports),
        mode="block",
        waivers="none",
        scope=Scope(
            include=(
                "agentflow_core/extensions/**",
                "agentflow_core/app/extension_api.py",
                "agentflow_core/app/extension_artifacts.py",
            )
        ),
        fix=api.PRIVATE_REEXPORT_FIX,
        example="agentflow_core/extensions/__init__.py",
        rationale=(
            "Whatever a public root exports is a contract. A name defined in a `_`-prefixed module looks free to "
            "change, so a later rename there silently breaks installed extensions."
        ),
    ),
]
