"""Level-1 ``available_artifacts`` catalog rendering.

The catalog block must inject each type's name + label + one-line summary
(``description``) and a load-before-emit instruction — NOT the full teaching
body. The body is Level-2 content served on demand by ``load_artifact_spec``.
"""

from __future__ import annotations

import importlib

import pytest

from framework.artifacts import Artifact

pytestmark = [pytest.mark.unit]

_PROMPT = importlib.import_module("prompts.dynamic.available_artifacts.PROMPT")


def _artifact(*, name: str, description: str, body: str) -> Artifact:
    return Artifact(
        id=f"id-{name}",
        name=name,
        description=description,
        label=name.replace("_", " ").title(),
        icon="sparkles",
        body=body,
        default_status="Draft",
        in_progress_status="",
    )


def test_renders_summary_not_teaching_body():
    specs = [
        _artifact(
            name="report",
            description="A standalone Markdown document. Emit <report> when the user wants a document to export.",
            body="**Report:** `<report><title>...</title><content>...</content></report>` Required: title, content.",
        )
    ]

    xml = _PROMPT._render_xml(specs)

    assert "<name>report</name>" in xml
    assert "<label>Report</label>" in xml
    assert "A standalone Markdown document" in xml
    # The per-type UUID is not rendered — the model references types by name.
    assert "<id>" not in xml
    # The full tag contract (teaching body) must NOT be injected.
    assert "<report><title>" not in xml
    assert "Required: title, content" not in xml
    assert "<teaching>" not in xml


def test_includes_load_before_emit_instruction():
    specs = [_artifact(name="draft_email", description="An email draft.", body="**Email Draft:** ...")]

    xml = _PROMPT._render_xml(specs)

    assert "<instructions>" in xml
    assert "load_artifact_spec" in xml
    # The load-before-emit mandate is scoped to authored-XML types; ref-tag /
    # tool-driven types are explicitly exempted so the model doesn't over-call.
    assert "authored-XML types" in xml
    assert "ref tag" in xml


def test_escapes_summary_markup():
    specs = [_artifact(name="records_table", description="Rows & <records> table.", body="body")]

    xml = _PROMPT._render_xml(specs)

    assert "Rows &amp; &lt;records&gt; table." in xml
