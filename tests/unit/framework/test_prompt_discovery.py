"""Tests for static ``PROMPT.md`` discovery — frontmatter parsing and folder
name handling. Dynamic ``PROMPT.py`` discovery is exercised indirectly by the
integration-level prompt-block-cache tests."""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolate_prompt_block_registry():
    """Snapshot the global block registry so ``discover_prompts`` side-effects
    don't leak between tests — discovery calls ``static_block`` which writes
    into the process-wide registry, and we don't want test fixture blocks
    hanging around for any downstream test that iterates ``get_all_blocks()``.
    """
    from framework.prompts.block_registry import prompt_block_registry

    snapshot = dict(prompt_block_registry._blocks)
    yield
    prompt_block_registry._blocks = snapshot


def _write_static_prompt_md(dir_path: Path, folder_name: str, frontmatter: str, body: str = "Body text.") -> Path:
    folder = dir_path / "static" / folder_name
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "PROMPT.md"
    path.write_text(f"---\n{frontmatter}\n---\n{body}\n", encoding="utf-8")
    return path


def _write_dynamic_prompt_py(dir_path: Path, folder_name: str, body_lines: list[str]) -> Path:
    folder = dir_path / "dynamic" / folder_name
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "PROMPT.py"
    path.write_text("\n".join(body_lines) + "\n", encoding="utf-8")
    return path


def test_valid_static_block_is_registered(tmp_path: Path):
    _write_static_prompt_md(tmp_path, "plain_block", "agents: [MainAgent]\ndescription: test\ncategory: context")

    from framework.prompts.discovery import discover_prompts

    result = discover_prompts(tmp_path)
    assert "plain_block" in result.static
    assert result.errors == {}


def test_numeric_prefix_is_stripped_from_block_name(tmp_path: Path):
    _write_static_prompt_md(
        tmp_path,
        "10-prefix_test_soul",
        "agents: [MainAgent]\ndescription: soul\ncategory: core",
    )

    from framework.prompts.discovery import discover_prompts

    result = discover_prompts(tmp_path)
    assert result.static == ["prefix_test_soul"]


def test_duplicate_numeric_prefix_is_rejected(tmp_path: Path):
    alpha_folder = _write_static_prompt_md(
        tmp_path,
        "10-alpha",
        "agents: [MainAgent]\ndescription: alpha\ncategory: core",
    ).parent
    beta_folder = _write_static_prompt_md(
        tmp_path,
        "10-beta",
        "agents: [MainAgent]\ndescription: beta\ncategory: core",
    ).parent

    from framework.prompts.discovery import discover_prompts

    result = discover_prompts(tmp_path)

    assert result.static == ["alpha"]
    duplicate_error = next(
        message for message in result.errors.values() if "Duplicate prompt folder order prefix 10" in message
    )
    assert str(alpha_folder) in duplicate_error
    assert str(beta_folder) in duplicate_error


def test_distinct_extension_prompt_sources_fail_instead_of_dropping_the_second(tmp_path):
    from framework.content_sources import ContentCollisionError
    from framework.prompts.block_registry import prompt_block_registry
    from framework.prompts.discovery import discover_prompts

    snapshot = dict(prompt_block_registry._blocks)
    try:
        roots = [tmp_path / name for name in ("first", "second")]
        for root, body in zip(roots, ("First body", "Second body"), strict=True):
            directory = root / "static" / "collision_prompt"
            directory.mkdir(parents=True)
            (directory / "PROMPT.md").write_text("---\ncategory: context\n---\n" + body, encoding="utf-8")
        discover_prompts(roots[0], source_layer="extension", skip_existing=True, raise_on_failure=True)
        discover_prompts(roots[0], source_layer="extension", skip_existing=True, raise_on_failure=True)
        with pytest.raises(ContentCollisionError, match="Duplicate extension prompt 'collision_prompt'"):
            discover_prompts(roots[1], source_layer="extension", skip_existing=True, raise_on_failure=True)
        assert prompt_block_registry.get_block("collision_prompt").content == "First body"
    finally:
        prompt_block_registry._blocks = snapshot


def test_prompt_block_agents_preserve_exact_names():
    from framework.prompts.block_registry import prompt_block_registry, static_block

    static_block(
        "targeted_block",
        "Group body.",
        agents=["MainAgent", "ModelCouncilAgent"],
        category="context",
    )

    registration = prompt_block_registry.get_block("targeted_block")
    assert registration is not None
    assert registration.agents == ["MainAgent", "ModelCouncilAgent"]


def test_prompt_block_roles_preserve_exact_execution_roles():
    from framework.prompts.block_registry import prompt_block_registry, static_block

    static_block(
        "role_targeted_block",
        "Role body.",
        roles=["sub_agent"],
        category="context",
    )

    registration = prompt_block_registry.get_block("role_targeted_block")
    assert registration is not None
    assert registration.agents == []
    assert registration.roles == ["sub_agent"]


def test_prompt_block_agent_aliases_are_rejected():
    from framework.prompts.block_registry import static_block

    with pytest.raises(ValueError, match="agent alias 'all_sub_agents' is not supported"):
        static_block(
            "alias_block",
            "Group body.",
            agents=["all_sub_agents"],
            category="context",
        )


def test_empty_prompt_block_agents_list_is_rejected():
    from framework.prompts.block_registry import static_block

    with pytest.raises(ValueError, match="agents=\\[\\]"):
        static_block("ambiguous_agents", "Body.", agents=[], category="context")


def test_empty_prompt_block_roles_list_is_rejected():
    from framework.prompts.block_registry import static_block

    with pytest.raises(ValueError, match="roles=\\[\\]"):
        static_block("ambiguous_roles", "Body.", roles=[], category="context")


@pytest.mark.parametrize("role", ["main_agent", "tool"])
def test_unknown_prompt_block_role_is_rejected(role: str):
    from framework.prompts.block_registry import static_block

    with pytest.raises(ValueError, match=f"unknown prompt block role '{role}'"):
        static_block("bad_role", "Body.", roles=[role], category="context")


def test_agent_singular_alias_is_rejected(tmp_path: Path):
    # ``agent:`` (singular) used to be an accepted alias. Plural ``agents:``
    # is now the only supported form; a singular key is flagged as an
    # unexpected frontmatter field so typos don't silently lose targeting.
    path = _write_static_prompt_md(tmp_path, "singular_alias", "agent: MainAgent\ndescription: bad\ncategory: context")

    from framework.prompts.discovery import discover_prompts

    result = discover_prompts(tmp_path)
    assert "singular_alias" not in result.static
    assert str(path.parent) in result.errors
    assert "Unexpected frontmatter fields" in result.errors[str(path.parent)]


def test_unknown_field_is_rejected(tmp_path: Path):
    _write_static_prompt_md(tmp_path, "bad_field", "agents: [MainAgent]\ndescription: x\nicon: star")

    from framework.prompts.discovery import discover_prompts

    result = discover_prompts(tmp_path)
    assert "bad_field" not in result.static
    assert any("Unexpected frontmatter fields" in msg for msg in result.errors.values())


@pytest.mark.parametrize(
    ("frontmatter", "expected"),
    [
        ("agents: [MainAgent]\ndescription:\ncategory: context", "``description`` frontmatter field must be a string"),
        ("agents: [MainAgent]\ndescription: ' padded '\ncategory: context", "cannot contain leading or trailing"),
        (
            "agents: [MainAgent]\ndescription: ''\ncategory: context",
            "``description`` frontmatter field cannot be blank",
        ),
        ("agents: [MainAgent]\ndescription: x\ncategory: ''", "``category`` frontmatter field cannot be blank"),
        ("agents: [MainAgent]\ndescription: x\ncategory: [context]", "``category`` frontmatter field must be a string"),
        (
            "agents: [MainAgent]\ndescription: x\ncategory: context\norder: '10'",
            "``order`` frontmatter field must be an integer",
        ),
        ("roles: sub_agent\ndescription: x\ncategory: context", "``roles`` must be list[str] | None; got str"),
    ],
)
def test_malformed_static_frontmatter_is_rejected(tmp_path: Path, frontmatter: str, expected: str):
    _write_static_prompt_md(tmp_path, "bad_frontmatter", frontmatter)

    from framework.prompts.discovery import discover_prompts

    result = discover_prompts(tmp_path)
    assert result.static == []
    assert any(expected in msg for msg in result.errors.values())


def test_non_raising_discovery_logs_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _write_static_prompt_md(tmp_path, "bad_field", "agents: [MainAgent]\ndescription: x\nicon: star")

    from framework.prompts import discovery

    warnings: list[str] = []
    monkeypatch.setattr(discovery.logger, "warning", lambda message, **_kwargs: warnings.append(message))

    result = discovery.discover_prompts(tmp_path, raise_on_failure=False)

    assert result.static == []
    assert any("Unexpected frontmatter fields" in msg for msg in result.errors.values())
    assert any("Failed to load prompt at" in message for message in warnings)


def test_underscore_folder_is_skipped(tmp_path: Path):
    _write_static_prompt_md(tmp_path, "_template", "agents: [MainAgent]\ndescription: x\ncategory: context")
    _write_static_prompt_md(tmp_path, "real_block", "agents: [MainAgent]\ndescription: x\ncategory: context")

    from framework.prompts.discovery import discover_prompts

    result = discover_prompts(tmp_path)
    assert "_template" not in result.static
    assert "real_block" in result.static


def test_both_md_and_py_in_same_folder_is_error(tmp_path: Path):
    folder = tmp_path / "static" / "dual_file"
    folder.mkdir(parents=True)
    (folder / "PROMPT.md").write_text(
        "---\nagents: [MainAgent]\ndescription: x\ncategory: context\n---\nBody", encoding="utf-8"
    )
    (folder / "PROMPT.py").write_text("# placeholder\n", encoding="utf-8")

    from framework.prompts.discovery import discover_prompts

    result = discover_prompts(tmp_path)
    assert "dual_file" not in result.static
    assert "dual_file" not in result.dynamic
    # Per-subtree check fires: a static folder must not contain a PROMPT.py.
    assert any("under static/ but contains PROMPT.py" in msg for msg in result.errors.values())


def test_static_subtree_rejects_python_block(tmp_path: Path):
    folder = tmp_path / "static" / "py_in_static"
    folder.mkdir(parents=True)
    (folder / "PROMPT.py").write_text("# misplaced\n", encoding="utf-8")

    from framework.prompts.discovery import discover_prompts

    result = discover_prompts(tmp_path)
    assert "py_in_static" not in result.static
    assert "py_in_static" not in result.dynamic
    assert any("under static/" in msg for msg in result.errors.values())


def test_dynamic_subtree_rejects_markdown_block(tmp_path: Path):
    folder = tmp_path / "dynamic" / "md_in_dynamic"
    folder.mkdir(parents=True)
    (folder / "PROMPT.md").write_text(
        "---\nagents: [MainAgent]\ndescription: x\ncategory: context\n---\nBody", encoding="utf-8"
    )

    from framework.prompts.discovery import discover_prompts

    result = discover_prompts(tmp_path)
    assert "md_in_dynamic" not in result.static
    assert "md_in_dynamic" not in result.dynamic
    assert any("under dynamic/" in msg for msg in result.errors.values())


def test_skip_existing_keeps_first_registered_block(tmp_path: Path):
    from framework.prompts.block_registry import prompt_block_registry, static_block
    from framework.prompts.discovery import discover_prompts

    static_block("collision", "Framework body.", agents=["MainAgent"], category="core")
    _write_static_prompt_md(
        tmp_path, "collision", "agents: [MainAgent]\ndescription: customer\ncategory: core", "Customer body."
    )

    result = discover_prompts(tmp_path, skip_existing=True)

    assert not result.static and not result.dynamic
    assert result.errors == {}
    assert prompt_block_registry.get_block("collision").content == "Framework body."


def test_skip_existing_only_skips_blocks_registered_before_this_root(tmp_path: Path):
    from framework.prompts.discovery import discover_prompts

    _write_static_prompt_md(
        tmp_path,
        "10-collision",
        "agents: [MainAgent]\ndescription: first\ncategory: core",
        "First body.",
    )
    _write_static_prompt_md(
        tmp_path,
        "20-collision",
        "agents: [MainAgent]\ndescription: second\ncategory: core",
        "Second body.",
    )

    result = discover_prompts(tmp_path, skip_existing=True)

    assert result.static == ["collision"]
    assert len(result.errors) == 1
    assert any("Duplicate prompt block registration" in msg for msg in result.errors.values())


def test_dynamic_prompt_must_register_folder_canonical_name(tmp_path: Path):
    from framework.prompts.discovery import discover_prompts

    folder = _write_dynamic_prompt_py(
        tmp_path,
        "customer_alias",
        [
            "from framework.prompts.block_registry import prompt_block",
            "",
            "@prompt_block(name='different_name')",
            "async def render():",
            "    return 'bad'",
        ],
    ).parent

    result = discover_prompts(tmp_path)

    assert not result.static and not result.dynamic
    assert str(folder) in result.errors
    assert "must register exactly the folder's canonical name" in result.errors[str(folder)]


def test_skip_existing_restores_existing_block_when_dynamic_prompt_alias_collides(tmp_path: Path):
    from framework.prompts.block_registry import prompt_block_registry, static_block
    from framework.prompts.discovery import discover_prompts

    static_block("framework_block", "Framework body.", agents=["MainAgent"], category="core")
    folder = _write_dynamic_prompt_py(
        tmp_path,
        "customer_alias",
        [
            "from framework.prompts.block_registry import prompt_block",
            "",
            "@prompt_block(name='framework_block')",
            "async def render():",
            "    return 'Customer body.'",
        ],
    ).parent

    result = discover_prompts(tmp_path, skip_existing=True)

    assert not result.static and not result.dynamic
    assert str(folder) in result.errors
    assert prompt_block_registry.get_block("framework_block").content == "Framework body."
