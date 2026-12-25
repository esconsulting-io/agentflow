from __future__ import annotations

from pathlib import Path
import re

from agentflow_core.artifacts.defaults import get_artifact_default
from agentflow_core.artifacts.html_safety import (
    HTML_SANDBOX_CONTRACT,
    MAX_HTML_ATTRIBUTES,
    MAX_HTML_BYTES,
    MAX_HTML_DEPTH,
    MAX_MOTION_DURATION_SECONDS,
    MOTION_HTML_CONTRACT,
)


async def test_canvas_contract_text_comes_only_from_the_validator() -> None:
    """Fails when a canvas spec drops the validator's contract or a canvas skill restates its limits."""
    assert HTML_SANDBOX_CONTRACT in get_artifact_default("html_canvas").body
    motion_spec = get_artifact_default("motion_html_canvas").body
    assert HTML_SANDBOX_CONTRACT in motion_spec
    assert MOTION_HTML_CONTRACT in motion_spec

    limits = {
        str(MAX_HTML_BYTES // 1024),
        str(MAX_HTML_DEPTH),
        str(MAX_HTML_ATTRIBUTES),
        str(MAX_MOTION_DURATION_SECONDS),
    }
    skills_root = Path(__file__).resolve().parents[3] / "agentflow_core/bundled/skills"
    for skill_file in (
        skills_root / "html-canvas" / "SKILL.md",
        skills_root / "motion-html-canvas" / "SKILL.md",
        skills_root / "motion-html-canvas" / "frame-contract.md",
    ):
        restated = {limit for limit in limits if re.search(rf"\b{limit}\b", skill_file.read_text(encoding="utf-8"))}
        assert restated == set(), f"{skill_file.name} restates sandbox limits {sorted(restated)}"
