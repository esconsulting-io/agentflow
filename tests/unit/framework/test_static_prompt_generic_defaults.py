from __future__ import annotations

from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.fast]

_REPO_ROOT = Path(__file__).resolve().parents[3]
_STATIC_PROMPT_FILES = (
    _REPO_ROOT / "prompts" / "static" / "10-soul" / "PROMPT.md",
    _REPO_ROOT / "prompts" / "static" / "20-role" / "PROMPT.md",
    _REPO_ROOT / "prompts" / "static" / "30-constitution" / "PROMPT.md",
    _REPO_ROOT / "prompts" / "static" / "85-mentions" / "PROMPT.md",
)
_FORBIDDEN_TERMS = (
    "Syncly",
    "syncly",
    "Customer Success",
    "customer success",
    "CSM",
    "CSMs",
    "post-sales",
    "tenant",
    "Tenant",
)


@pytest.mark.parametrize("prompt_file", _STATIC_PROMPT_FILES)
def test_framework_static_prompt_defaults_are_standalone(prompt_file: Path) -> None:
    content = prompt_file.read_text()

    found = [term for term in _FORBIDDEN_TERMS if term in content]

    assert found == []
