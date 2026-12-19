from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel

from scripts import check_extension_api as api


class _Principal(BaseModel):
    subject: str
    scope: _Scope | None = None


class _Scope(BaseModel):
    name: str


def _sym(kind: str, *params: str) -> dict[str, object]:
    return {"kind": kind, "params": list(params)}


def test_additive_changes_are_not_breaking() -> None:
    old = {"m.f": _sym("callable", "a:positional_or_keyword")}
    new = {
        "m.f": _sym("callable", "a:positional_or_keyword", "b:keyword_only?"),
        "m.g": _sym("callable"),
    }

    assert api.breaking_changes(old, new) == []


def test_removals_and_tightening_are_breaking() -> None:
    old = {
        "m.gone": _sym("callable"),
        "m.kind": _sym("class"),
        "m.f": _sym("callable", "a:positional_or_keyword", "b:keyword_only?", "c:keyword_only?"),
    }
    new = {
        "m.kind": _sym("callable"),
        "m.f": _sym("callable", "a:keyword_only", "b:keyword_only", "d:keyword_only"),
    }

    assert api.breaking_changes(old, new) == [
        "m.f: parameter 'a' kind changed",
        "m.f: parameter 'b' became required",
        "m.f: parameter 'c' removed",
        "m.f: new required parameter 'd'",
        "m.gone: removed",
        "m.kind: kind class -> callable",
    ]


def test_examples_and_doc_blocks_must_import_public_roots(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "guide.md").write_text(
        "text\n\n```python\nfrom framework.extensions.api.tools import tool\nfrom config.settings import X\n```\n"
        "```python\n... not python ...\n```\n",
        encoding="utf-8",
    )
    package = tmp_path / "examples" / "demo" / "demo"
    package.mkdir(parents=True)
    (package / "agent.py").write_text(
        "from demo.tools import helper\nfrom app.extension_api import get_current_user\nimport framework.plugins\n",
        encoding="utf-8",
    )

    assert sorted(api.private_imports(tmp_path)) == [
        ("docs/guide.md", 5, "config.settings"),
        ("examples/demo/demo/agent.py", 3, "framework.plugins"),
    ]


def test_public_roots_may_not_import_private_modules_or_names() -> None:
    source = (
        "from __future__ import annotations\n"
        "from app.endpoints.artifact_response import ArtifactResponse\n"
        "from app.endpoints._artifact_response import artifact_to_response\n"
        "from app.endpoints import _podcast_voice_catalog, artifacts\n"
        "from ._internal import helper\n"
        "from ..core import _hidden\n"
        "import framework._private.thing\n"
    )

    assert api.imported_private_modules(source, "framework.extensions.api") == [
        (3, "app.endpoints._artifact_response"),
        (4, "app.endpoints._podcast_voice_catalog"),
        (5, "framework.extensions.api._internal"),
        (6, "framework.extensions.core._hidden"),
        (7, "framework._private.thing"),
    ]


def test_model_with_a_forward_reference_reports_its_real_constructor() -> None:
    assert api.describe(_Principal) == {"kind": "class", "params": ["subject:keyword_only", "scope:keyword_only?"]}


def test_repository_surface_matches_snapshot() -> None:
    assert api.main([]) == 0
