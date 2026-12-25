from __future__ import annotations

from pathlib import Path

import pytest

from agentflow_core.skills.defaults import scan_skill_root


def test_skill_folder_with_both_markdown_and_template_is_rejected(tmp_path: Path) -> None:
    skill_dir = tmp_path / "ambiguous"
    skill_dir.mkdir()
    for filename in ("SKILL.md", "SKILL.md.j2"):
        (skill_dir / filename).write_text("---\ndescription: Ambiguous.\n---\nBody.\n", encoding="utf-8")

    with pytest.raises(ValueError, match="contains both SKILL.md and SKILL.md.j2"):
        scan_skill_root(tmp_path)
