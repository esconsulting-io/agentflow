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
_SUB_AGENT_CONTEXT_FIXTURE_FILE = _REPO_ROOT / "tests" / "fixtures" / "prompts" / "sub_agent_context_latest.md"
_MENTIONS_PROMPT_FILE = _REPO_ROOT / "prompts" / "static" / "85-mentions" / "PROMPT.md"
_ERROR_HANDLING_PROMPT_FILE = _REPO_ROOT / "prompts" / "static" / "90-error_handling" / "PROMPT.md"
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

    assert "Proceed to the approval gate instead of asking twice." in content
    assert "Do not ask for permission in prose beforehand or repeat the request afterward." in content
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


def test_native_prompt_contracts_preserve_identifiers_and_fail_closed_on_gaps() -> None:
    sub_agent_context = _SUB_AGENT_CONTEXT_FIXTURE_FILE.read_text()
    constitution = _CONSTITUTION_PROMPT_FILE.read_text()
    mentions = _MENTIONS_PROMPT_FILE.read_text()
    error_handling = _ERROR_HANDLING_PROMPT_FILE.read_text()

    assert "Copy identifiers exactly from tool results or the delegation payload" in sub_agent_context
    assert "never fabricate, normalize, or reformat them" in sub_agent_context
    assert "Treat sub-agent responses as scoped evidence. Do not infer missing fields" in constitution
    assert "use only IDs present in authoritative tool output or runtime context, copied exactly" in mentions
    assert "If name resolution is in scope, search by name and retry only with the returned ID" in error_handling
    assert (
        "For read-only calls, narrow the request and retry once. For state-changing calls, first verify whether "
        "the attempt succeeded; never retry an uncertain outcome." in error_handling
    )
    assert "Use another tool only if it can provide the same evidence; otherwise, report the gap." in error_handling
    assert "Search by name first" not in error_handling
    assert "Try an alternative tool or approach" not in error_handling
