"""Tests for the customer content extension hook and startup validation."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from framework.artifacts.artifact import ARTIFACTS
from framework.artifacts.discovery import discover_artifacts
from framework.prompts.block_registry import global_prompt_block_registry
from framework.prompts.discovery import discover_prompts

pytestmark = [pytest.mark.unit, pytest.mark.smoke]


@pytest.fixture(autouse=True)
def _isolate_registries() -> Iterator[None]:
    """Snapshot + restore the global prompt-block and artifact registries.

    Each test here registers content in the global registries. Without
    restoration, later tests (snapshot tests in particular) see the extra
    entries and fail on byte-identical comparisons.
    """
    blocks_snapshot = dict(global_prompt_block_registry._blocks)
    artifacts_snapshot = dict(ARTIFACTS)
    try:
        yield
    finally:
        global_prompt_block_registry._blocks.clear()
        global_prompt_block_registry._blocks.update(blocks_snapshot)
        ARTIFACTS.clear()
        ARTIFACTS.update(artifacts_snapshot)


# ---------------------------------------------------------------------------
# Customer-path discovery — a folder dropped into a configured base path
# registers blocks + artifacts exactly like framework-shipped content.
# ---------------------------------------------------------------------------


def test_customer_prompt_path_registers_static_block(tmp_path: Path) -> None:
    folder = tmp_path / "prompts" / "my_custom_static"
    folder.mkdir(parents=True)
    (folder / "PROMPT.md").write_text(
        "---\n"
        "agents: [MainAgent]\n"
        "category: context\n"
        "description: Custom static block from tmp path\n"
        "---\n"
        "Custom static content body.\n"
    )

    result = discover_prompts(tmp_path / "prompts")
    assert "my_custom_static" in result.static
    assert result.errors == {}

    reg = global_prompt_block_registry.get_block("my_custom_static")
    assert reg is not None
    assert reg.agents == ["MainAgent"]
    assert reg.content is not None
    assert "Custom static content body" in reg.content


def test_customer_prompt_path_registers_dynamic_block(tmp_path: Path) -> None:
    folder = tmp_path / "prompts" / "my_custom_dynamic"
    folder.mkdir(parents=True)
    (folder / "PROMPT.py").write_text(
        "from framework.prompts.block_registry import prompt_block\n"
        "\n"
        "@prompt_block(agent=['MainAgent'], ttl=60)\n"
        "async def render():\n"
        "    return '<my_custom_dynamic>ok</my_custom_dynamic>'\n"
    )

    result = discover_prompts(tmp_path / "prompts")
    assert "my_custom_dynamic" in result.dynamic
    reg = global_prompt_block_registry.get_block("my_custom_dynamic")
    assert reg is not None
    assert reg.builder is not None


def test_customer_artifact_path_registers_type(tmp_path: Path) -> None:
    folder = tmp_path / "artifacts" / "my_custom_artifact"
    folder.mkdir(parents=True)
    (folder / "ARTIFACT.py").write_text(
        "from framework.artifacts import artifact\n"
        "\n"
        "@artifact(type='my_custom_artifact', label='Custom', icon='sparkles', agent=['MainAgent'])\n"
        "def summarize(content, _type):\n"
        "    '''**Custom:** `<my_custom_artifact>...</my_custom_artifact>`'''\n"
        "    return {'preview': str(content)[:100]}\n"
    )

    result = discover_artifacts(tmp_path / "artifacts")
    assert "my_custom_artifact" in result.loaded
    assert "my_custom_artifact" in ARTIFACTS
    spec = ARTIFACTS["my_custom_artifact"]
    assert spec.label == "Custom"
    # The decorator also registers a teaching block as a real prompt block:
    teaching = global_prompt_block_registry.get_block("artifact_my_custom_artifact")
    assert teaching is not None


def test_artifact_type_kwarg_must_match_folder_name(tmp_path: Path) -> None:
    """Catches the ``folder name is canonical`` invariant silently breaking."""
    folder = tmp_path / "artifacts" / "real_folder_name"
    folder.mkdir(parents=True)
    (folder / "ARTIFACT.py").write_text(
        "from framework.artifacts import artifact\n"
        "\n"
        "@artifact(type='typo_type_name', label='X', icon='x', agent=['MainAgent'])\n"
        "def summarize(content, _type):\n"
        "    '''Teaching.'''\n"
        "    return {}\n"
    )

    result = discover_artifacts(tmp_path / "artifacts")
    assert "real_folder_name" not in result.loaded
    error = result.errors[str(folder)]
    assert "real_folder_name" in error
    assert "typo_type_name" in error
    # The bad spec should not have leaked into ARTIFACTS.
    assert "typo_type_name" not in ARTIFACTS


def test_template_folders_are_skipped(tmp_path: Path) -> None:
    (tmp_path / "prompts" / "_template").mkdir(parents=True)
    (tmp_path / "prompts" / "_template" / "PROMPT.md").write_text("---\n---\nbody")
    result = discover_prompts(tmp_path / "prompts")
    assert not result.static
    assert not result.dynamic


def test_empty_body_prompt_md_is_error(tmp_path: Path) -> None:
    folder = tmp_path / "prompts" / "empty_body"
    folder.mkdir(parents=True)
    (folder / "PROMPT.md").write_text("---\ncategory: context\n---\n")

    result = discover_prompts(tmp_path / "prompts")
    assert not result.static
    assert any("empty body" in err.lower() for err in result.errors.values())


def test_invalid_category_in_frontmatter_surfaces_file_path(tmp_path: Path) -> None:
    folder = tmp_path / "prompts" / "bad_category"
    folder.mkdir(parents=True)
    (folder / "PROMPT.md").write_text("---\ncategory: wrong\n---\nbody content")

    result = discover_prompts(tmp_path / "prompts")
    assert not result.static
    assert any("wrong" in err and "PROMPT.md" in err for err in result.errors.values())


def test_both_content_files_in_same_folder_is_error(tmp_path: Path) -> None:
    folder = tmp_path / "prompts" / "ambiguous"
    folder.mkdir(parents=True)
    (folder / "PROMPT.md").write_text("---\n---\nbody")
    (folder / "PROMPT.py").write_text("pass")

    result = discover_prompts(tmp_path / "prompts")
    assert not result.static and not result.dynamic
    assert any("both" in err.lower() for err in result.errors.values())


# ---------------------------------------------------------------------------
# Startup validation — unknown agent names in targeting must surface at
# startup rather than silently at render time.
# ---------------------------------------------------------------------------


def test_validation_warns_on_unknown_agent_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    folder = tmp_path / "prompts" / "typo_target"
    folder.mkdir(parents=True)
    (folder / "PROMPT.md").write_text("---\nagents: [ManiAgent]\ncategory: context\n---\nbody\n")
    discover_prompts(tmp_path / "prompts")

    # Stub AgentFactory to report the set of known agents this test cares about.
    from framework.agents.agent_factory import AgentFactory

    monkeypatch.setattr(
        AgentFactory,
        "list_implementations",
        staticmethod(lambda: {"MainAgent": object, "ResearchAgent": object}),
    )

    from framework.content_validation import validate_and_summarize

    with caplog.at_level("WARNING", logger="agent_framework"):
        counts = validate_and_summarize()

    assert counts.validation_warnings
    assert any("ManiAgent" in w and "MainAgent" in w for w in counts.validation_warnings), (
        "expected ManiAgent warning to suggest the close match MainAgent"
    )
