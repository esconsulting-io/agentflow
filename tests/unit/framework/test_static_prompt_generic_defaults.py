from __future__ import annotations

from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.fast]

_REPO_ROOT = Path(__file__).resolve().parents[3]
_STATIC_PROMPT_FILES = (
    _REPO_ROOT / "prompts" / "static" / "10-soul" / "PROMPT.md",
    _REPO_ROOT / "prompts" / "static" / "20-role" / "PROMPT.md",
    _REPO_ROOT / "prompts" / "static" / "21-data_provenance" / "PROMPT.md",
    _REPO_ROOT / "prompts" / "static" / "30-constitution" / "PROMPT.md",
    _REPO_ROOT / "prompts" / "static" / "85-mentions" / "PROMPT.md",
)
_CONSTITUTION_PROMPT_FILE = _REPO_ROOT / "prompts" / "static" / "30-constitution" / "PROMPT.md"
_ACTION_GUIDANCE_PROMPT_FILE = _REPO_ROOT / "prompts" / "static" / "75-action_guidance" / "PROMPT.md"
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


def test_action_guidance_owns_approval_and_outbound_action_policy() -> None:
    content = _ACTION_GUIDANCE_PROMPT_FILE.read_text()
    constitution = _CONSTITUTION_PROMPT_FILE.read_text()

    assert "Do the work; let the approval flow be the confirmation." in content
    assert 'never ask "should I?" in prose before calling one' in content
    assert "outbound communications" in content
    assert "approval flow" not in constitution
    assert "outbound communications" not in constitution
    assert "Draft, do not send" not in content
    assert "Suggest, do not decide" not in content
    assert "Prepare, do not execute" not in content


def test_static_prompt_prose_omits_runtime_role_placement_details() -> None:
    prompt_text = "\n".join(path.read_text() for path in (_REPO_ROOT / "prompts" / "static").glob("*/PROMPT.md"))

    assert "user-role messages" not in prompt_text
    assert "reply goes to the parent LLM" not in prompt_text
    assert "prior assistant turns" not in prompt_text
